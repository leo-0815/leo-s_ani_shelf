const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const copy=v=>JSON.parse(JSON.stringify(v));
let saved,fail=false,tail=Promise.resolve();
// Small transactional IDB double: browser verification separately exercises
// the real implementation. Aborted/failed writes never publish staged state.
const db={createObjectStore(){},close(){},transaction(_name,mode){
  const tx={aborted:false,abort(){this.aborted=true;queueMicrotask(()=>this.onabort?.());}};
  tx.objectStore=()=>({get(){
    const request={};const run=async()=>{
      request.result=saved?copy(saved):undefined;request.onsuccess?.();
      await Promise.resolve();
      if(tx.aborted)return;
      if(fail && mode==='readwrite'){tx.onerror?.();return;}
      if(tx.staged)saved=copy(tx.staged);
      tx.oncomplete?.();
    };
    tail=tail.then(run);return request;
  },put(value){tx.staged=copy(value);}});
  return tx;
}};
const indexedDB={open(){const req={};queueMicrotask(()=>{req.result=db;req.onupgradeneeded?.();req.onsuccess?.();});return req;}};
const context=vm.createContext({window:{indexedDB},indexedDB,URL,URLSearchParams,Intl,Date,Set,Map,JSON,Number,Promise});
vm.runInContext(fs.readFileSync(path.join(__dirname,'..','web','content-filters.js'),'utf8'),context);
vm.runInContext(fs.readFileSync(path.join(__dirname,'..','web','guest.js'),'utf8'),context);
const guest=context.window.AniShelfGuest;
const catalog=[1,2,3].map(id=>({id,title:'測試書 '+id,series_title:'測試書',series_key:'series',publisher_code:'test',publisher_name:'測試出版社',media_type:'novel',release_status:id===3?'scheduled':'available',release_date:'2026-10-20',release_precision:'day',content_rating:'general',bl_category:''}));
const requests=[];
async function transport(url,options={}){
  requests.push([url,options]);
  const u=new URL(url,'https://test.invalid');
  if(u.pathname==='/api/guest/book-batch')return {items:catalog.filter(b=>u.searchParams.get('ids').split(',').includes(String(b.id)))};
  if(u.pathname==='/api/guest/series/detail')return {items:copy(catalog),publisher_code:'test',series_title:'測試書',series_key:'series',media_type:'novel',has_more:false};
  if(u.pathname==='/api/guest/resolve')return {items:copy(catalog),has_more:false,next_after_id:3};
  if(u.pathname.match(/^\/api\/guest\/books\/\d+$/))return copy(catalog.find(b=>b.id===Number(u.pathname.split('/').at(-1))));
  if(u.pathname==='/api/guest/stats')return {total:3,scheduled:1,available:2,unknown:0,scheduled_undated:0};
  throw Error('Unexpected network '+url);
}
const write=(p,payload)=>guest.api(p,{method:'POST',body:JSON.stringify(payload)},transport);
(async()=>{
  const initial=await guest.read();assert.equal(initial.preferences.general_audience,true);
  assert.equal(initial.preferences.content_mode,'general');
  for(const legacy of [true,false]) {
    const old=guest.empty();old.preferences={general_audience:legacy};
    assert.equal(guest.parseBackup(guest.backup(old)).preferences.content_mode,legacy?'general':'all');
  }
  for(const mode of ['general','bl','r18','all']) {
    await write('/api/preferences',{content_mode:mode});
    assert.equal((await guest.read()).preferences.content_mode,mode);
    assert.equal(guest.parseBackup(guest.backup(await guest.read())).preferences.content_mode,mode);
    await guest.api('/api/books/1',{},transport);
    assert.equal(new URL(requests.at(-1)[0],'https://test.invalid').searchParams.get('content_mode'),mode);
  }
  await assert.rejects(write('/api/preferences',{content_mode:'invalid'}),/模式/);
  await write('/api/preferences',{general_audience:true});
  const bad=guest.backup(initial);bad.data.books['__proto__']={id:1};
  // JSON parsed prototype-like keys are never accepted as book IDs.
  assert.throws(()=>guest.parseBackup(JSON.parse('{"format":"anishelf-guest","version":1,"data":{"version":1,"books":{"__proto__":{}},"wishlist":{},"collection":{},"custom":{},"follows":[],"dismissed":[]}}')),/識別碼/);
  assert.throws(()=>guest.parseBackup({format:'anishelf-guest',version:9}),/備份/);
  await write('/api/wishlist/1',{state:'purchased',notes:'KEEP',paid_price:123});
  await guest.api('/api/wishlist/1',{method:'DELETE'},transport);
  let data=await guest.read();assert.equal(data.wishlist[1],undefined);assert.equal(data.collection[1].notes,'KEEP');
  const owned=await guest.api('/api/books?collection=1',{},transport);
  assert.equal(owned.total,1);assert.equal(owned.items[0].is_owned,true);
  assert.equal(owned.items[0].wishlist_state,null);
  await write('/api/series/follow',{publisher:'test',series_title:'測試書',media_type:'novel',scope:'all',following:true});
  data=await guest.read();assert.ok(data.wishlist[2]);assert.ok(data.wishlist[3]);assert.equal(data.wishlist[1],undefined);
  await guest.api('/api/wishlist/2',{method:'DELETE'},transport);
  guest.reset();await guest.api('/api/home',{},transport);
  assert.equal((await guest.read()).wishlist[2],undefined,'refresh must not re-add explicitly removed tracked books');
  await write('/api/series/follow',{publisher:'test',series_title:'測試書',media_type:'novel',following:false});
  data=await guest.read();assert.equal(data.follows.length,0);assert.ok(data.collection[1]);assert.ok(data.wishlist[3]);
  await write('/api/collection/custom',{title:'私人書',notes:'manual',media_type:'manga'});
  const backup=guest.parseBackup(guest.backup(await guest.read()));
  const current=guest.validate(await guest.read());current.collection[1].notes='newer';
  guest.merge(current,backup);assert.equal(current.collection[1].notes,'newer');assert.equal(Object.keys(current.custom).length,1);
  const payload=guest.payload(current);assert.equal(payload.collection[0].book_id,1);assert.equal(payload.custom[0].title,'私人書');
  for(const [url,opts] of requests){assert.ok(url.startsWith('/api/guest/'));assert.ok(!(opts.body||'').includes('KEEP'));assert.ok(!(opts.body||'').includes('manual'));}
  const before=JSON.stringify(await guest.read());fail=true;
  await assert.rejects(write('/api/collection/custom',{title:'不得假裝保存'}),/未儲存/);
  fail=false;assert.equal(JSON.stringify(await guest.read()),before);
  await assert.rejects(write('/api/collection/custom',{title:'bad',paid_price:-1}),/價格/);
  await assert.rejects(guest.api('/api/update',{method:'POST',body:'{}'},transport),/Google/);
  guest.reset();let renewals=0,reads=0;
  const renew=async(url)=>{
    if(url==='/api/guest/start'){renewals++;return {};}
    if(++reads===1){const e=new Error('expired');e.guestExpired=true;throw e;}
    return copy(catalog[0]);
  };
  await guest.api('/api/books/1',{},renew);assert.equal(renewals,1);assert.equal(reads,2);
  guest.reset();renewals=0;
  const stillExpired=async(url)=>{
    if(url==='/api/guest/start'){renewals++;return {};}
    const e=new Error('expired');e.guestExpired=true;throw e;
  };
  await assert.rejects(guest.api('/api/books/1',{},stillExpired),/expired/);assert.equal(renewals,1,'renewal must not loop');
  const separate=guest.empty();separate.follows=[{publisher:'test',series_key:'series',media_type:'novel',scope:'all'}];
  assert.equal(guest.decorate({...catalog[0],media_type:'manga'},separate).series_following,false);
  const legacy=guest.empty();
  legacy.collection[90]={id:7,notes:'legacy owned'};
  legacy.books[90]={...catalog[0],id:90,canonical_book_id:1};
  let promoted=guest.decorate({...catalog[0],previous_ids:[90]},legacy);
  assert.equal(promoted.id,90);assert.equal(promoted.canonical_book_id,1);
  assert.equal(promoted.collection.notes,'legacy owned');
  promoted=guest.decorate(catalog[0],legacy);
  assert.equal(promoted.id,90,'refreshed legacy snapshot still decorates canonical catalog rows');
  // Confirm a refreshed module (like a page reload) reads the same IDB state.
  await write('/api/preferences',{content_mode:'all'});
  let releaseOld, batchReads=0, started;
  const firstBatch=new Promise(resolve=>started=resolve);
  const delayed=async(url,options)=>{
    if(new URL(url,'https://test.invalid').pathname==='/api/guest/book-batch') {
      batchReads++;
      if(batchReads===1) {started();await new Promise(resolve=>releaseOld=resolve);return {items:[{...catalog[0],content_rating:'restricted_18'}]};}
      return {items:[]};
    }
    return transport(url,options);
  };
  const oldRefresh=guest.api('/api/books?collection=1',{},delayed);
  await firstBatch;await write('/api/preferences',{content_mode:'general'});
  const newRefresh=guest.api('/api/books?collection=1',{},delayed);
  releaseOld();await oldRefresh;
  const refreshed=await newRefresh;
  assert.ok(refreshed.items.every(book=>book.id<0),'old all-mode refresh cannot restore hidden books after mode change');
  assert.equal(refreshed.total,1,'private manual book remains visible');
  assert.equal(batchReads,2);
  assert.ok((await guest.read()).collection[1],'visibility change must preserve ownership');
  vm.runInContext(fs.readFileSync(path.join(__dirname,'..','web','guest.js'),'utf8'),context);
  assert.equal((await context.window.AniShelfGuest.read()).collection[1].notes,'KEEP');
  for (const size of [100,300,1000]) {
    saved=guest.empty();guest.reset();
    const books=Array.from({length:size},(_,i)=>({...catalog[0],id:i+1,title:'大量系列 '+(i+1)}));
    let failPage=size===1000, failed=false, offsets=[];
    const largeTransport=async(url,options={})=>{
      const u=new URL(url,'https://test.invalid');
      if(u.pathname==='/api/guest/series/detail')return {items:books.slice(0,200),publisher_code:'test',series_title:'測試書',series_key:'series',media_type:'novel'};
      if(u.pathname==='/api/guest/resolve') {
        const after=JSON.parse(options.body).after;offsets.push(after);
        if(failPage && after===200){failPage=false;failed=true;throw Error('429 rate limit');}
        return {items:books.slice(after,after+200),has_more:after+200<size,next_after_id:Math.min(after+200,size)};
      }
      if(u.pathname==='/api/guest/book-batch')return {items:u.searchParams.get('ids').split(',').map(id=>books[Number(id)-1])};
      return {items:[],total:size};
    };
    const result=await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'test',series_title:'測試書',media_type:'novel',scope:'all',following:true})},largeTransport);
    if(failed) {
      assert.match(result.warning,/保存/);
      assert.equal((await guest.read()).refreshCursor.after,200);
      assert.equal(Object.keys((await guest.read()).wishlist).length,200,'partial pages committed before rate limit');
      vm.runInContext(fs.readFileSync(path.join(__dirname,'..','web','guest.js'),'utf8'),context);
      await context.window.AniShelfGuest.api('/api/home',{},largeTransport);
      assert.equal(offsets.filter(x=>x===0).length,1,'reload resumes cursor, not page zero');
    }
    const complete=await guest.read();
    assert.equal(Object.keys(complete.wishlist).length,size);
    assert.equal(complete.follows[0].seen.length,size);
    assert.equal(complete.refreshCursor,undefined);
  }
  // Followed-series shelf: empty, scopes, same-title publisher/media separation,
  // content preferences (hidden != unfollow), cross-page pagination, and stop-follow refresh.
  saved=guest.empty();guest.reset();
  const followedCalls=[];
  const multiCatalog=[
    {id:101,title:'同名作 1',series_title:'同名作',series_key:'same',volume_label:'1',publisher_code:'pubA',publisher_name:'甲社',media_type:'manga',release_status:'scheduled',release_date:'2026-10-20',release_precision:'day',content_rating:'general',bl_category:'',author:'作者A',cover_url:'https://example.invalid/101.jpg'},
    {id:102,title:'同名作 1',series_title:'同名作',series_key:'same',volume_label:'1',publisher_code:'pubA',publisher_name:'甲社',media_type:'novel',release_status:'available',release_date:'2026-10-18',release_precision:'day',content_rating:'general',bl_category:'',author:'作者A',cover_url:'https://example.invalid/102.jpg'},
    {id:103,title:'同名作 1',series_title:'同名作',series_key:'same',volume_label:'1',publisher_code:'pubB',publisher_name:'乙社',media_type:'manga',release_status:'available',release_date:'2026-10-15',release_precision:'day',content_rating:'general',bl_category:'',author:'作者B',cover_url:'https://example.invalid/103.jpg'},
    {id:104,title:'限制級系列 1',series_title:'限制級系列',series_key:'adult',volume_label:'1',publisher_code:'pubA',publisher_name:'甲社',media_type:'novel',release_status:'scheduled',release_date:'2026-10-25',release_precision:'day',content_rating:'restricted_18',bl_category:'',author:'作者C',cover_url:'https://example.invalid/104.jpg'},
    {id:105,title:'系列丙 1',series_title:'系列丙',series_key:'s3',volume_label:'1',publisher_code:'pubB',publisher_name:'乙社',media_type:'novel',release_status:'available',release_date:'2026-10-12',release_precision:'day',content_rating:'general',bl_category:'',author:'作者D',cover_url:'https://example.invalid/105.jpg'},
    {id:106,title:'系列丁 1',series_title:'系列丁',series_key:'s4',volume_label:'1',publisher_code:'pubA',publisher_name:'甲社',media_type:'manga',release_status:'available',release_date:'2026-10-10',release_precision:'day',content_rating:'general',bl_category:'',author:'作者E',cover_url:'https://example.invalid/106.jpg'},
  ];
  const visibleForMode=(book,mode)=>mode==='all' || (mode==='r18' && !book.bl_category) || (mode==='bl' && book.content_rating!=='restricted_18') || (book.content_rating!=='restricted_18' && !book.bl_category);
  const multiTransport=async(url,options={})=>{
    followedCalls.push([url,options]);
    const u=new URL(url,'https://test.invalid');
    if(u.pathname==='/api/guest/series/detail') {
      const mode=u.searchParams.get('content_mode') || 'general';
      const pub=u.searchParams.get('publisher'), title=u.searchParams.get('title'), media=u.searchParams.get('media_type'), key=u.searchParams.get('series_key');
      const items=multiCatalog.filter(b=>b.publisher_code===pub && b.media_type===media && (key ? b.series_key===key : b.series_title===title) && visibleForMode(b,mode));
      return {items:copy(items),publisher_code:pub,series_title:title || items[0].series_title,series_key:items[0].series_key,media_type:media,has_more:false};
    }
    if(u.pathname==='/api/guest/resolve') {
      const body=JSON.parse(options.body);
      const mode=body.content_mode || 'general';
      const items=multiCatalog.filter(b=>visibleForMode(b,mode) && body.series.some(s=>s.publisher===b.publisher_code && s.series_key===b.series_key && s.media_type===b.media_type));
      return {items:copy(items),has_more:false,next_after_id:items.at(-1)?.id || 0};
    }
    if(u.pathname==='/api/guest/book-batch') {
      const mode=u.searchParams.get('content_mode') || 'general';
      const ids=u.searchParams.get('ids').split(',').map(Number);
      return {items:copy(multiCatalog.filter(b=>ids.includes(b.id) && visibleForMode(b,mode)))};
    }
    if(u.pathname==='/api/guest/books/101') return copy(multiCatalog[0]);
    if(u.pathname==='/api/guest/series') {
      const mode=u.searchParams.get('content_mode') || 'general';
      return {items:multiCatalog.filter(b=>visibleForMode(b,mode)).map(b=>({publisher_code:b.publisher_code,publisher_name:b.publisher_name,series_title:b.series_title,series_key:b.series_key,media_type:b.media_type,book_count:1,volume_count:1,first_date:b.release_date,last_date:b.release_date,scheduled_count:b.release_status==='scheduled'?1:0,cover_url:b.cover_url})),total:6,offset:0,limit:60};
    }
    if(u.pathname==='/api/guest/stats') return {total:6,scheduled:2,available:4,unknown:0,scheduled_undated:0};
    throw Error('Unexpected guest network '+url);
  };
  const emptyFollowed=await guest.api('/api/series?followed=1&limit=2&offset=0',{},multiTransport);
  assert.equal(emptyFollowed.total,0);assert.equal(emptyFollowed.items.length,0);
  await assert.rejects(guest.api('/api/series?followed=bad',{},multiTransport),/追蹤/);
  await guest.api('/api/preferences',{method:'POST',body:JSON.stringify({content_mode:'all'})},multiTransport);
  await guest.api('/api/wishlist/101',{method:'POST',body:JSON.stringify({state:'purchased',notes:'KEEP_GUEST'})},multiTransport);
  await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'pubA',series_title:'同名作',media_type:'manga',scope:'future',following:true})},multiTransport);
  await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'pubB',series_title:'同名作',media_type:'manga',scope:'all',following:true})},multiTransport);
  await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'pubA',series_title:'限制級系列',media_type:'novel',scope:'future',following:true})},multiTransport);
  await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'pubB',series_title:'系列丙',media_type:'novel',scope:'all',following:true})},multiTransport);
  await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'pubA',series_title:'系列丁',media_type:'manga',scope:'future',following:true})},multiTransport);
  // All-series tab annotates follow_scope for followed items only (pubA novel stays unfollowed).
  const allSeriesTab=await guest.api('/api/series?limit=60&offset=0',{},multiTransport);
  const byId=new Map(allSeriesTab.items.map(r=>[`${r.publisher_code}:${r.series_key}:${r.media_type}`,r]));
  assert.equal(byId.get('pubA:same:manga').follow_scope,'future');
  assert.equal(byId.get('pubA:same:novel').is_following,false);
  assert.equal(byId.get('pubA:same:novel').follow_scope,'');
  assert.equal(byId.get('pubB:same:manga').follow_scope,'all');
  // Cross-page pagination on followed=1 (5 items across 3 pages of size 2).
  const fp1=await guest.api('/api/series?followed=1&limit=2&offset=0',{},multiTransport);
  const fp2=await guest.api('/api/series?followed=1&limit=2&offset=2',{},multiTransport);
  const fp3=await guest.api('/api/series?followed=1&limit=2&offset=4',{},multiTransport);
  assert.equal(fp1.total,5);assert.equal(fp2.total,5);assert.equal(fp3.total,5);
  assert.deepEqual([...fp1.items,...fp2.items,...fp3.items].map(r=>`${r.publisher_code}:${r.series_key}:${r.media_type}`),
    ['pubA:adult:novel','pubA:same:manga','pubB:same:manga','pubB:s3:novel','pubA:s4:manga']);
  // Publisher and query filters run before count & pagination.
  const pubBOnly=await guest.api('/api/series?followed=1&publishers=pubB&limit=1&offset=0',{},multiTransport);
  assert.equal(pubBOnly.total,2);assert.equal(pubBOnly.items.length,1);assert.equal(pubBOnly.items[0].publisher_code,'pubB');
  // Content preference hides R18 series from list, home, and stats WITHOUT deleting the follow.
  await guest.api('/api/preferences',{method:'POST',body:JSON.stringify({content_mode:'general'})},multiTransport);
  const genFollowed=await guest.api('/api/series?followed=1&limit=60&offset=0',{},multiTransport);
  assert.equal(genFollowed.total,4);
  assert.ok(!genFollowed.items.some(r=>r.series_key==='adult'));
  assert.equal((await guest.api('/api/home',{},multiTransport)).counts.followed_series,4);
  assert.equal((await guest.api('/api/stats',{},multiTransport)).followed_series,4);
  assert.equal((await guest.read()).follows.length,5,'hiding by preference must not unfollow');
  // Switching back to all restores the hidden followed series.
  await guest.api('/api/preferences',{method:'POST',body:JSON.stringify({content_mode:'all'})},multiTransport);
  assert.equal((await guest.api('/api/series?followed=1&limit=60&offset=0',{},multiTransport)).total,5);
  assert.equal((await guest.api('/api/home',{},multiTransport)).counts.followed_series,5);
  // Stop following pubA/same/manga updates list & home count while preserving pubB/same/manga, wishlist, and collection.
  await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'pubA',series_title:'同名作',series_key:'same',media_type:'manga',following:false})},multiTransport);
  const afterStop=await guest.api('/api/series?followed=1&limit=60&offset=0',{},multiTransport);
  assert.equal(afterStop.total,4);
  assert.ok(!afterStop.items.some(r=>r.publisher_code==='pubA' && r.series_key==='same'));
  assert.ok(afterStop.items.some(r=>r.publisher_code==='pubB' && r.series_key==='same' && r.follow_scope==='all'));
  assert.equal((await guest.api('/api/home',{},multiTransport)).counts.followed_series,4);
  const afterData=await guest.read();
  assert.equal(afterData.collection[101].notes,'KEEP_GUEST');
  assert.ok(afterData.wishlist[101]);
  // Same publisher + same media + same display title, distinct series_key (alpha vs beta):
  // stopping beta with series_key MUST remove only beta and keep alpha intact.
  multiCatalog.push(
    {id:107,title:'重名顯示 1',series_title:'重名顯示',series_key:'alpha',volume_label:'1',publisher_code:'pubA',publisher_name:'甲社',media_type:'manga',release_status:'scheduled',release_date:'2026-10-22',release_precision:'day',content_rating:'general',bl_category:'',author:'作者F',cover_url:null},
    {id:108,title:'重名顯示 1',series_title:'重名顯示',series_key:'beta',volume_label:'1',publisher_code:'pubA',publisher_name:'甲社',media_type:'manga',release_status:'scheduled',release_date:'2026-10-21',release_precision:'day',content_rating:'general',bl_category:'',author:'作者G',cover_url:null},
  );
  await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'pubA',series_title:'重名顯示',series_key:'alpha',media_type:'manga',scope:'future',following:true})},multiTransport);
  await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'pubA',series_title:'重名顯示',series_key:'beta',media_type:'manga',scope:'all',following:true})},multiTransport);
  await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'pubA',series_title:'重名顯示',series_key:'beta',media_type:'manga',following:false})},multiTransport);
  const remainingSameDisplay=(await guest.read()).follows.filter(f=>f.series_title==='重名顯示');
  assert.deepEqual(remainingSameDisplay.map(f=>f.series_key),['alpha'],'stopping beta must remove only beta and keep alpha');
  // Stopping an unfollowed key with the same display title must NOT fall back to deleting alpha.
  await guest.api('/api/series/follow',{method:'POST',body:JSON.stringify({publisher:'pubA',series_title:'重名顯示',series_key:'gamma',media_type:'manga',following:false})},multiTransport);
  assert.deepEqual((await guest.read()).follows.filter(f=>f.series_title==='重名顯示').map(f=>f.series_key),['alpha'],'unknown series_key must not fall back to same-title alpha');
  // Every guest request stays strictly on /api/guest/* public endpoints.
  for(const [url] of followedCalls) {
    assert.ok(url.startsWith('/api/guest/'),'guest followed shelf must never call account endpoints: '+url);
    assert.ok(!url.includes('followed=1'),'guest followed filter must never hit public cache');
  }
  console.log('Guest storage, privacy, 100/300/1000-book tracking, followed-series shelf and interrupted cursor resume OK');
})().catch(error=>{console.error(error);process.exit(1);});
