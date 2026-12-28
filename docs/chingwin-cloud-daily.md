# 青文雲端日更

使用原有的 GitHub Actions「Scheduled catalog update」（台北時間每日 08:15）。青文透過公開 HTTP 讀取公告、預定出書表、漫畫與小說分類及商品頁，沿用同一資料庫寫入和去重流程。手動 HTML 匯入仍是獨立入口。

- 只驗青文官網：手動執行此 workflow，將 `test_publisher_only` 選為 `chingwin_probe`。這個 job 不需要資料庫憑證，不寫書目、不發通知。
- 只暫停青文：將 GitHub Actions repository variable `ANISHELF_CHINGWIN_AUTO_UPDATE` 設為 `false`。沒有設定時，正式排程預設開啟；其他出版社不受影響。
- 若青文回傳網站驗證頁、拒絕或限流，該輪不再請求青文。日更結果會顯示 `chingwin_cloud.status: paused` 及原因；其他出版社繼續，既有手動匯入也可照常使用。真正的解析、連線或寫入錯誤仍走原有錯誤處理。
