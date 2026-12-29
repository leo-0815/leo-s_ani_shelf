import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from unittest.mock import patch

from app.abuse import ReadSessionHints, RequestError
from app.auth import SESSION_COOKIE
from app.db import DatabaseUnavailable
from app.resource_guards import ResourceGuard, ReadDenied, protected_read, read_cost
from tests import test_guest as guest_tests


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.now = [0.0]
        self.guard = ResourceGuard(clock=lambda:self.now[0], max_wait=0)

    def public(self, owner='a', path='books', query=None, loader=None):
        return self.guard.public(owner, path, query or {}, loader or (lambda:{'items':[{'id':1,'title':'book'}]}))

    def test_public_cache_is_shared_but_mutation_and_preferences_are_isolated(self):
        calls=[]
        def load(): calls.append(1); return {'items':[{'title':'general'}]}
        result=self.public(query={'general':'1'},loader=load)
        result['items'][0]['title']='mutated'
        self.assertEqual(self.public('b',query={'general':'1'},loader=load)['items'][0]['title'],'general')
        self.public('b',query={'general':'0'},loader=load)
        self.assertEqual(len(calls),2)
        self.assertEqual(self.guard.snapshot()['cache_hits'],1)

    def test_ttl_expiry_and_invalidation(self):
        calls=[]
        def load(): calls.append(1);return {'items':[]}
        self.public(loader=load);self.now[0]=19;self.public(loader=load)
        self.now[0]=20;self.public(loader=load)
        self.guard.invalidate();self.public(loader=load)
        self.assertEqual(len(calls),3)

    def test_inflight_invalidation_never_repopulates_old_data(self):
        self.public(loader=lambda:(self.guard.invalidate() or {'items':[]}))
        self.assertEqual(self.guard.snapshot()['cache_entries'],0)

    def test_cache_is_bounded_by_entries_and_bytes(self):
        self.guard=ResourceGuard(clock=lambda:0,cache_entries=2,cache_bytes=90,max_wait=0)
        for i in range(5):self.public(query={'q':str(i)},loader=lambda:{'items':['x'*20]})
        snapshot=self.guard.snapshot()
        self.assertLessEqual(snapshot['cache_entries'],2)
        self.assertLessEqual(snapshot['cache_bytes'],90)
        self.public(query={'q':'large'},loader=lambda:{'items':['x'*100]})
        self.assertLessEqual(self.guard.snapshot()['cache_bytes'],90)

    def test_cached_reads_still_consume_identity_cost_and_retry_does_not_extend(self):
        self.guard=ResourceGuard(clock=lambda:self.now[0],minute_budget=6,max_wait=0)
        self.public();self.public()
        with self.assertRaises(ReadDenied) as denied:self.public()
        self.assertEqual(denied.exception.status,429)
        self.assertEqual(denied.exception.retry_after,60)
        self.now[0]=59
        with self.assertRaises(ReadDenied) as denied:self.public()
        self.assertEqual(denied.exception.retry_after,1)
        self.now[0]=60;self.public()

    def test_long_window_cannot_be_reset_by_waiting_a_minute(self):
        self.guard=ResourceGuard(clock=lambda:self.now[0],hour_budget=6,max_wait=0)
        self.public();self.now[0]=65;self.public()
        self.now[0]=130
        with self.assertRaises(ReadDenied) as denied:self.public()
        self.assertEqual(denied.exception.retry_after,3470)
        self.now[0]=3600;self.public()

    def test_identity_capacity_does_not_evict_active_budgets(self):
        self.guard=ResourceGuard(clock=lambda:self.now[0],identity_capacity=2,max_wait=0)
        self.public('a');self.public('b')
        with self.assertRaises(ReadDenied):self.public('c')
        self.assertEqual(len(self.guard.guest_identities),2)
        self.now[0]=3600;self.public('c')
        self.assertEqual(len(self.guard.guest_identities),1)

    def test_guest_miss_budget_is_shared_but_cache_hits_survive(self):
        self.guard=ResourceGuard(clock=lambda:0,global_budget=6,max_wait=0)
        self.public('a')
        with self.assertRaises(ReadDenied):self.public('b',query={'q':'different'})
        self.public('b')
        self.assertEqual(self.guard.snapshot()['guest_global_denied'],1)

    def test_singleflight_and_concurrency_bound_work_before_loader(self):
        entered,finish=Event(),Event()
        self.guard=ResourceGuard(concurrency=1,max_wait=0)
        def load():entered.set();self.assertTrue(finish.wait(3));return {'items':[]}
        with ThreadPoolExecutor(max_workers=2) as pool:
            future=pool.submit(self.public,loader=load)
            self.assertTrue(entered.wait(1))
            with self.assertRaises(ReadDenied):self.public('b')
            with self.assertRaises(ReadDenied):self.public('b',query={'q':'new'})
            self.assertEqual(self.guard.snapshot()['active_reads'],1)
            finish.set();future.result()
        self.assertEqual(self.guard.snapshot()['active_reads'],0)
        self.public('b',query={'q':'new'})

    def test_bounded_wait_allows_normal_parallel_page_reads(self):
        entered,waiting,finish=Event(),Event(),Event()
        self.guard=ResourceGuard(concurrency=1,max_wait=1,queue_capacity=1)
        def first():entered.set();self.assertTrue(finish.wait(2));return {'items':[]}
        def second():waiting.set();return {'items':[]}
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(self.public,loader=first);self.assertTrue(entered.wait(1))
            b=pool.submit(self.public,'b','books',{'q':'next'},second)
            finish.set();a.result();b.result()
        self.assertTrue(waiting.is_set());self.assertEqual(self.guard.snapshot()['queued_reads'],0)

    def test_100_simulated_callers_cannot_start_more_than_two_expensive_reads(self):
        entered, finish, lock = Event(), Event(), Lock()
        loads = [0]
        self.guard = ResourceGuard(concurrency=2, max_wait=0)
        def load():
            with lock:
                loads[0] += 1
                if loads[0] == 2:entered.set()
            self.assertTrue(finish.wait(5))
            return {'items':[]}
        def attempt(i):
            try:self.public('caller'+str(i),query={'q':str(i)},loader=load)
            except ReadDenied:return 'denied'
            return 'allowed'
        with ThreadPoolExecutor(max_workers=16) as pool:
            first=[pool.submit(attempt,i) for i in range(2)]
            self.assertTrue(entered.wait(2))
            denied=list(pool.map(attempt,range(2,102)))
            self.assertEqual(denied.count('denied'),100)
            self.assertEqual(loads[0],2)
            finish.set()
            self.assertEqual([f.result() for f in first],['allowed','allowed'])
        self.assertEqual(self.guard.snapshot()['active_reads'],0)

    def test_exceptions_release_slots_and_failures_are_not_cached(self):
        def fail():raise DatabaseUnavailable('test')
        for i in range(3):
            with self.assertRaises(DatabaseUnavailable):self.public(query={'q':str(i)},loader=fail)
        self.assertEqual(self.guard.snapshot()['active_reads'],0)
        self.assertEqual(self.guard.snapshot()['cache_entries'],0)
        with self.assertRaises(ReadDenied) as denied:self.public()
        self.assertEqual(denied.exception.retry_after,10)
        self.now[0]=10;self.public()

    def test_validation_errors_do_not_open_circuit(self):
        def fail():raise RequestError('bad',404)
        for i in range(3):
            with self.assertRaises(RequestError):self.public(query={'q':str(i)},loader=fail)
        self.assertEqual(self.guard.snapshot()['failed_reads'],0)
        self.public()

    def test_client_disconnects_do_not_open_database_circuit(self):
        for _ in range(3):
            with self.assertRaises(BrokenPipeError), self.guard.read('a','/api/books',{}):
                raise BrokenPipeError('client disconnected')
        self.assertEqual(self.guard.snapshot()['failed_reads'],0)
        self.assertEqual(self.guard.snapshot()['cooldown_seconds'],0)
        self.assertEqual(self.guard.snapshot()['active_reads'],0)

    def test_driver_errors_are_counted_without_importing_driver_or_exposing_sql(self):
        class OperationalError(Exception):__module__='pymysql.err'
        with self.assertRaises(OperationalError), self.guard.read('a','/api/books',{}):
            raise OperationalError('not returned in metrics')
        self.assertEqual(self.guard.snapshot()['failed_reads'],1)
        self.assertNotIn('not returned',str(self.guard.snapshot()))

    def test_three_slow_reads_open_short_circuit_without_background_work(self):
        def slow():self.now[0]+=5;return {'items':[]}
        for i in range(3):self.public(query={'q':str(i)},loader=slow)
        self.assertEqual(self.guard.snapshot()['cooldown_seconds'],10)
        with self.assertRaises(ReadDenied):self.public(query={'q':'miss'})
        self.public('b',query={'q':'2'}) # fresh PUBLIC cache still usable
        self.now[0]=25;self.public(query={'q':'miss'})

    def test_private_reads_never_enter_shared_cache(self):
        for owner in ('a','b'):
            with self.guard.read(owner,'/api/books',{}):pass
        self.assertEqual(self.guard.snapshot()['cache_entries'],0)

    def test_routes_and_costs_keep_writes_and_machine_sync_separate(self):
        for path in ('/api/books','/api/guest/book-batch','/api/guest/resolve','/api/home','/api/export.csv'):
            self.assertTrue(protected_read(path))
        for path in ('/api/auth/me','/api/notifications/test-email','/api/wishlist/1','/api/catalog-sync/books','/api/health','/api/resource-guards'):
            self.assertFalse(protected_read(path))
        self.assertGreater(read_cost('/api/books',{'limit':'200'}),read_cost('/api/books',{'limit':'20'}))
        self.assertGreater(read_cost('/api/books',{'offset':'5000'}),read_cost('/api/books',{}))


class ResourceHTTPTests(unittest.TestCase):
    def setUp(self):
        guest_tests.GuestHTTPTests.setUp(self)
        self.stack.enter_context(patch('app.server.READ_SESSION_HINTS', ReadSessionHints(clock=lambda: self.now[0])))

    cleanup=guest_tests.GuestHTTPTests.cleanup
    request=guest_tests.GuestHTTPTests.request

    def test_guest_cost_denied_before_public_loader_or_auth_db(self):
        for i in range(12):self.assertEqual(self.request('/api/guest/books?limit=200&q='+str(i))[0],200)
        status,headers,data=self.request('/api/guest/books?limit=200&q=next')
        self.assertEqual(status,429);self.assertEqual(headers['Retry-After'],'60')
        self.assertEqual(data['rate_limit_bucket'],'read-budget')
        self.assertEqual(self.public.call_count,12);self.auth.assert_not_called()

    def test_cross_guest_cache_and_preference_separation(self):
        self.request('/api/guest/books?general=1')
        _,token=guest_tests.guest.issue();h={'Cookie':guest_tests.guest.COOKIE+'='+token}
        self.request('/api/guest/books?general=1',headers=h)
        self.assertEqual(self.public.call_count,1)
        self.request('/api/guest/books?general=0',headers=h)
        self.assertEqual(self.public.call_count,2)

    def test_guest_read_budget_and_identity_slots_leave_room_for_account_reads(self):
        user = {'id': 7, 'role': 'user', 'general_audience': True}
        self.auth.return_value = user
        headers = {'Cookie': SESSION_COOKIE + '=account'}
        guard = ResourceGuard(clock=lambda: 0, global_budget=12, identity_capacity=1, max_wait=0)
        with (patch('app.server.RESOURCES', guard),
              patch('app.server.read_allowlist_user_ids', return_value=frozenset({7})),
              patch('app.server.list_books', return_value={'items': []}) as books):
            # Both guest entrypoints charge the same guest lane.
            self.assertEqual(self.request('/api/guest/books')[0], 200)
            self.assertEqual(self.request('/api/guest/books?q=next')[0], 200)
            self.assertEqual(self.request('/api/guest/books?q=over-budget')[0], 503)
            with self.assertRaises(ReadDenied), guard.read(
                    'guest:' + self.visitor, '/api/guest/resolve', {}, guest=True):
                self.fail('guest resolve must respect guest budget')
            self.assertEqual(self.request('/api/guest/resolve', 'POST', {'series': []})[0], 503)
            self.resolve.assert_not_called()
            self.assertEqual(guard.snapshot()['guest_global_denied'], 3)
            with patch('app.server.read_allowlist_user_ids', return_value=frozenset()):
                self.assertEqual(self.request('/api/books', headers=headers)[0], 200)
            self.assertEqual(self.request('/api/books', headers=headers)[0], 200)
            self.assertEqual(books.call_count, 2)
            self.assertEqual(guard.snapshot()['global_cost_used'], 12)
            self.assertEqual(guard.snapshot()['guest_global_cost_used'], 6)

    def test_busy_read_still_allows_private_write_and_admin_only_metrics(self):
        from app import server
        user={'id':7,'role':'user','general_audience':True,'csrf_token':'csrf'}
        self.auth.return_value=user
        h={'Cookie':SESSION_COOKIE+'=real','X-CSRF-Token':'csrf'}
        guard=ResourceGuard(clock=lambda:0,global_budget=0,max_wait=0)
        with patch('app.server.RESOURCES',guard),patch('app.server.set_preferences',return_value={'ok':True}) as save:
            self.assertEqual(self.request('/api/books',headers=h)[0],503)
            self.assertEqual(self.request('/api/preferences','POST',{'general_audience':True},h)[0],200)
            save.assert_called_once()
            self.assertEqual(self.request('/api/resource-guards',headers=h)[0],403)
            self.auth.return_value={**user,'role':'admin'}
            status,_,data=self.request('/api/resource-guards',headers=h)
            self.assertEqual(status,200);self.assertEqual(data['global_denied'],1)
            self.assertNotIn('identities',data);self.assertNotIn('cache',data)

    def test_authenticated_notes_are_never_shared_across_accounts(self):
        self.auth.return_value={'id':7,'role':'user','general_audience':True}
        h={'Cookie':SESSION_COOKIE+'=real'}
        with patch('app.server.list_books',side_effect=lambda filters,owner,*args:{'items':[{'wishlist_notes':str(owner)}],'total':1}) as load:
            self.assertEqual(self.request('/api/books',headers=h)[2]['items'][0]['wishlist_notes'],'7')
            self.auth.return_value={'id':8,'role':'user','general_audience':True}
            self.assertEqual(self.request('/api/books',headers=h)[2]['items'][0]['wishlist_notes'],'8')
            self.assertEqual(load.call_count,2)

    def test_unauthorized_admin_reads_do_not_consume_global_read_budget(self):
        self.auth.return_value={'id':7,'role':'user','general_audience':True}
        guard=ResourceGuard(clock=lambda:0,max_wait=0)
        with patch('app.server.RESOURCES',guard):
            for path in ('/api/quality','/api/release-checks','/api/export.json'):
                self.assertEqual(self.request(path,headers={'Cookie':SESSION_COOKIE+'=real'})[0],403)
            self.assertEqual(guard.snapshot()['global_cost_used'],0)

    def test_only_verified_listed_account_can_exceed_both_personal_read_limits(self):
        user = {'id': 7, 'role': 'user', 'general_audience': True}
        headers = {'Cookie': SESSION_COOKIE + '=' + 'a' * 64}
        other = {'Cookie': SESSION_COOKIE + '=' + 'b' * 64, 'X-User-Id': '7'}
        guard = ResourceGuard(clock=lambda: 0, minute_budget=6, hour_budget=6, max_wait=0)
        self.auth.side_effect = lambda cookie: (
            user if cookie == headers['Cookie'] else {**user, 'id': 8} if cookie == other['Cookie'] else None
        )
        with (patch('app.server.read_allowlist_user_ids', return_value=frozenset({7})),
              patch('app.server.RESOURCES', guard),
              patch('app.server.list_books', return_value={'items': []}) as load):
            for _ in range(21):
                self.assertEqual(self.request('/api/books', headers=headers)[0], 200)
            self.assertEqual(self.request('/api/books?user_id=7', headers=other)[0], 200)
            self.assertEqual(self.request('/api/books?user_id=7', headers=other)[0], 200)
            status, _, data = self.request('/api/books?user_id=7', headers=other)
            self.assertEqual((status, data['rate_limit_bucket']), (429, 'read-budget'))
            self.assertEqual(self.request('/api/books?limit=201', headers=headers)[0], 400)
            self.assertEqual(self.request('/api/books?user_id=7', headers={'Cookie': headers['Cookie'] + 'wrong'})[0], 401)
            self.assertEqual(load.call_count, 23)
            self.assertEqual(guard.snapshot()['global_cost_used'], 69)

    def test_allowlist_keeps_capacity_global_budget_and_db_circuit(self):
        self.auth.return_value = {'id': 7, 'role': 'user', 'general_audience': True}
        headers = {'Cookie': SESSION_COOKIE + '=' + 'a' * 64}
        with (patch('app.server.read_allowlist_user_ids', return_value=frozenset({7})),
              patch('app.server.list_books', return_value={'items': []}) as load):
            guard = ResourceGuard(clock=lambda: 0, minute_budget=1, global_budget=3, max_wait=0, concurrency=1)
            with patch('app.server.RESOURCES', guard):
                with guard.read('test', '/api/books/1', {}):
                    self.assertEqual(self.request('/api/books', headers=headers)[0], 503)
                self.assertEqual(self.request('/api/books', headers=headers)[0], 503)
                self.assertEqual(guard.snapshot()['global_denied'], 1)
            guard = ResourceGuard(clock=lambda: 0, max_wait=0)
            guard.cooldown_until = 10
            with patch('app.server.RESOURCES', guard):
                self.assertEqual(self.request('/api/books', headers=headers)[0], 503)
                self.assertEqual(guard.snapshot()['circuit_denied'], 1)
            load.assert_not_called()

    def test_allowlist_does_not_apply_to_auth_guest_admin_or_write(self):
        self.auth.return_value = {'id': 7, 'role': 'user', 'general_audience': True, 'csrf_token': 'csrf'}
        headers = {'Cookie': SESSION_COOKIE + '=' + 'a' * 64, 'X-CSRF-Token': 'csrf'}
        with (patch('app.server.read_allowlist_user_ids', return_value=frozenset({7})),
              patch('app.server.set_preferences', return_value={'ok': True}) as save):
            self.assertEqual(self.request('/api/quality', headers=headers)[0], 403)
            self.assertEqual(self.request('/api/export.json', headers=headers)[0], 403)
            for _ in range(20):
                self.assertEqual(self.request('/api/auth/me', headers=headers)[0], 200)
                self.assertEqual(self.request('/api/preferences', 'POST', {'general_audience': True}, headers)[0], 200)
                self.assertEqual(self.request('/api/guest/books')[0], 200)
            self.assertEqual(self.request('/api/auth/me', headers=headers)[0], 429)
            self.assertEqual(self.request('/api/preferences', 'POST', {'general_audience': True}, headers)[0], 429)
            self.assertEqual(self.request('/api/guest/books')[0], 429)
            self.assertEqual(save.call_count, 20)

    def test_login_lookup_fuse_still_applies_on_allowlisted_reads(self):
        from app import server
        self.auth.return_value = {'id': 7, 'role': 'user', 'general_audience': True}
        token = 'a' * 64
        headers = {'Cookie': SESSION_COOKIE + '=' + token}
        with (patch('app.server.read_allowlist_user_ids', return_value=frozenset({7})),
              patch('app.server.list_books', return_value={'items': []}) as load):
            self.assertEqual(self.request('/api/books', headers=headers)[0], 200)
            self.auth.reset_mock()
            load.reset_mock()
            pre_key = f"pre:{server.session_identity(token, '')}:browse"
            for _ in range(20):
                self.assertEqual(server.LIMITER.check(pre_key), 0)
            for _ in range(server.VERIFIED_LOOKUPS):
                self.assertEqual(server.AUTH_LOOKUPS.check('verified', server.VERIFIED_LOOKUPS), 0)
            self.assertEqual(self.request('/api/books', headers=headers)[0], 429)
            self.auth.assert_not_called()
            load.assert_not_called()

    def test_exhausted_unlisted_or_invalid_session_retries_do_not_use_auth_budget(self):
        from app import server
        guard = ResourceGuard(clock=lambda: 0, minute_budget=100, max_wait=0)
        with (patch('app.server.read_allowlist_user_ids', return_value=frozenset({7})),
              patch('app.server.RESOURCES', guard),
              patch('app.server.list_books', return_value={'items': []}) as load):
            for i, (user, expected) in enumerate(((None, 401), ({'id': 8, 'role': 'user'}, 200))):
                headers = {'Cookie': SESSION_COOKIE + '=' + str(i) * 64}
                self.auth.return_value = user
                for _ in range(20):
                    self.assertEqual(self.request('/api/books', headers=headers)[0], expected)
                for _ in range(10):
                    self.assertEqual(self.request('/api/books', headers=headers)[0], 429)
                self.assertEqual(self.auth.call_count, 20 * (i + 1))
            self.assertEqual(len(server.AUTH_LOOKUPS.entries['unverified']), 21)
            self.assertEqual(len(server.AUTH_LOOKUPS.entries['verified']), 19)
            self.assertEqual(load.call_count, 20)

    def test_warm_hint_never_authorizes_revoked_session(self):
        from app import server
        token = 'a' * 64
        headers = {'Cookie': SESSION_COOKIE + '=' + token}
        self.auth.return_value = {'id': 7, 'role': 'user'}
        with (patch('app.server.read_allowlist_user_ids', return_value=frozenset({7})),
              patch('app.server.list_books', return_value={'items': []}) as load):
            self.assertEqual(self.request('/api/books', headers=headers)[0], 200)
            self.assertTrue(server.READ_SESSION_HINTS.known(server.session_identity(token, ''), frozenset({7})))
            self.auth.return_value = None
            self.assertEqual(self.request('/api/books', headers=headers)[0], 401)
            self.assertFalse(server.READ_SESSION_HINTS.known(server.session_identity(token, ''), frozenset({7})))
            self.assertEqual(self.auth.call_count, 2)
            load.assert_called_once()

    def test_exempt_metadata_does_not_spend_nonexempt_session_quota(self):
        self.auth.return_value = {'id': 7, 'role': 'user'}
        headers = {'Cookie': SESSION_COOKIE + '=' + 'a' * 64}
        with (patch('app.server.read_allowlist_user_ids', return_value=frozenset({7})),
              patch('app.server.stats', return_value={'total': 0})):
            for _ in range(25):
                self.assertEqual(self.request('/api/stats', headers=headers)[0], 200)
            for _ in range(20):
                self.assertEqual(self.request('/api/preferences', headers=headers)[0], 200)
            self.assertEqual(self.request('/api/preferences', headers=headers)[0], 429)
            self.assertEqual(self.request('/api/stats', headers=headers)[0], 200)

    def test_read_allowlist_keeps_individual_cost_limits_on_export_calendar_and_admin_quality(self):
        self.auth.return_value = {'id': 7, 'role': 'admin'}
        headers = {'Cookie': SESSION_COOKIE + '=' + 'a' * 64}
        # Stub output format only (the shared HTTP fixture expects JSON).
        from app.server import Handler
        with (patch('app.server.read_allowlist_user_ids', return_value=frozenset({7})),
              patch.object(Handler, '_authenticated_get', lambda handler, parsed, user: handler._json({'ok': True}))):
            for path, budget in (('/api/export.csv?wishlist=1', 20), ('/api/calendar.ics', 20), ('/api/quality', 8)):
                with self.subTest(path=path), patch('app.server.RESOURCES', ResourceGuard(clock=lambda: 0, minute_budget=budget, max_wait=0)):
                    self.assertEqual(self.request(path, headers=headers)[0], 200)
                    status, _, data = self.request(path, headers=headers)
                    self.assertEqual((status, data['rate_limit_bucket']), (429, 'read-budget'))


if __name__=='__main__':unittest.main()
