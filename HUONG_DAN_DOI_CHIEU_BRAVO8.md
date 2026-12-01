# Hướng dẫn: Đối chiếu sản lượng chuyền treo với Bravo8

Module **Đối chiếu sản lượng** nằm ở app `general-dept`, đường dẫn `/rcp/dashboard/output-compare`.
Module này so sản lượng ra chuyền của 3 xí nghiệp chuyền treo (XN1-V1, XN2, XN3) với Bravo8 (`m29.cm_daily`).
Các tiêu chí so sánh là **Xí nghiệp – Tổ – Ngày SX – Mã hàng**. Module **không liên quan QLCL**.

## Luồng dữ liệu

```
Server XN1-V1 ─┐  app chuyền treo (port 8016)
Server XN2    ─┼─ đọc MES (MSD) + hanging_app.tPlanMaster
Server XN3    ─┘        │  POST /api/hanging-output/push  (X-API-Key)
                        ▼
              general-dept (port 8012) ── bảng rcp_hanging_output (DB general_dept)
                        │
                        └── đối chiếu với m29.cm_daily (Bravo8) → trang "Đối chiếu sản lượng"
```

- **Dữ liệu gửi đi:** mỗi dòng là 1 MONo × 1 ngày, gồm mã hàng và tổ (lấy từ `tPlanMaster.StyleNo` / `LineNo`) và sản lượng.
- **Cách tính sản lượng:** giống TV-1, tức là bước cuối của cụm 6 và cộng mọi bàn QC. Nếu MONo chưa cấu hình cụm 6 thì dùng trạm StRole=13.
  Nếu cách này ra 0 trong khi MES vẫn có sản phẩm ra chuyền (`IsOutput=1`), ví dụ do cụm 6 cấu hình trỏ nhầm bước, thì lấy số sản phẩm `IsOutput=1`.
  MONo con (bán thành phẩm, không có trong `tPlanMaster`) **không** được gửi.
- **Lịch gửi:** cứ 30 phút gửi lại 7 ngày gần nhất. Bên nhận **thay toàn bộ** dữ liệu của XN đó trong khoảng ngày được gửi,
  nên các số sửa muộn trên MES cũng được cập nhật.

---

## A. Cài đặt 1 lần ở server general-dept (trung tâm)

1. Tự tạo 1 API key (một chuỗi ngẫu nhiên, không lấy từ hệ thống nào) dùng chung cho cả 3 XN.
   Chạy lệnh dưới trên máy bất kỳ, rồi copy kết quả. Lệnh không ghi gì vào hệ thống:
   ```powershell
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
   Dán **cùng một chuỗi** vào `HANGING_OUTPUT_API_KEY` ở general-dept và `B8_COMPARE_API_KEY` ở cả 3 XN.
   Không commit key lên Git và không gửi qua kênh công khai. Muốn đổi key thì tạo chuỗi mới rồi thay ở cả 4 nơi.
2. Thêm vào `general-dept\.env`:
   ```
   HANGING_OUTPUT_API_KEY=<key vừa tạo>
   # APP_UNIT của app chuyền treo -> mã xn_quydoi trong cm_daily
   HANGING_UNIT_MAP="XN1-V1:U1,XN2:U2,XN3:U3"
   ```
   > `XN1-V1` = `U1` (XN01). `UV2` (VES2) không chạy chuyền treo nên không có trong map.
   > `AVG_SALARY_DATABASE_URL` phải trỏ tới DB `m29`, vì đây là nguồn `cm_daily` (đã có sẵn).
3. Khởi động lại general-dept. Bảng `rcp_hanging_output` sẽ tự được tạo khi `CREATE_TABLES_ON_STARTUP=true`.
4. Mở port 8012 trên firewall cho 3 server XN truy cập. Từ mỗi server XN, kiểm tra bằng lệnh:
   ```powershell
   Invoke-RestMethod http://<IP-general-dept>:8012/health     # -> status = ok
   ```

## B. Cài đặt ở **từng** server XN (XN1-V1, XN2, XN3)

1. Cập nhật code app chuyền treo lên bản có `app/b8_compare_push.py`, rồi khởi động lại app.
2. Thêm vào `.env` của app chuyền treo (cùng thư mục `run.ps1`):
   ```
   # Đơn vị của server này — mỗi máy 1 giá trị (đã có sẵn nếu đang sync QLCL)
   APP_UNIT=XN2                          # XN1-V1 / XN2 / XN3

   B8_COMPARE_API_URL=https://tonghop.hachibavn.com   # hoặc http://<IP-general-dept>:8012 trong LAN
   B8_COMPARE_API_KEY=<trùng HANGING_OUTPUT_API_KEY ở bước A>
   B8_COMPARE_SYNC_ENABLED=true
   B8_COMPARE_SYNC_INTERVAL_MINUTES=30
   B8_COMPARE_LOOKBACK_DAYS=7
   ```
   | Server | `APP_UNIT` | `HANGING_MES_DB` (giữ nguyên như đang chạy) |
   |---|---|---|
   | XN1-V1 | `XN1-V1` | DB MES của XN1 |
   | XN2 | `XN2` | DB MES của XN2 |
   | XN3 | `XN3` | DB MES của XN3 |

   > Nếu `.env` chưa có `APP_UNIT` thì app lấy giá trị `QLCL_DON_VI`. Phải có ít nhất 1 trong 2 biến,
   > nếu không đơn vị gửi đi sẽ là `XN` và bên general-dept không khớp được với Bravo8.
3. Kiểm tra dữ liệu **trước khi gửi** (dry-run: chỉ đọc MES, không gửi đi):
   ```powershell
   .\.venv\Scripts\python.exe scripts\push_b8_compare.py --dry-run --from 2026-11-24 --to 2026-11-30
   ```
   Kết quả in ra từng dòng `ngày · tổ · mã hàng · MONo · sản lượng`. Cần kiểm tra:
   - **tổ** là số tổ theo Bravo8 (ví dụ tổ ghép `4/2,7/2` thì để 4 hoặc 7 đều được);
   - **mã hàng** khớp với `ma_hang_rut_gon` của Bravo8 (ví dụ `352847`).
   Nếu sai, sửa MONo tương ứng trong trang Admin → Kế hoạch của app chuyền treo.
4. Backfill lịch sử (chạy 1 lần, chia sẵn từng 7 ngày):
   ```powershell
   .\.venv\Scripts\python.exe scripts\push_b8_compare.py --from 2026-09-01 --to 2026-11-30
   ```
5. Từ đó app tự gửi mỗi 30 phút. Có thể kiểm tra trạng thái khi đang đăng nhập admin:
   `GET http://localhost:8016/admin/api/b8-compare/status`.
   Muốn gửi lại thủ công thì dùng `POST /admin/api/b8-compare/push?date_from=...&date_to=...`.

## C. Kiểm tra trên trang đối chiếu

Vào `general-dept` → **Báo cáo → Đối chiếu sản lượng**.

- Thanh **"Dữ liệu chuyền treo"** liệt kê từng XN kèm giờ đẩy dữ liệu gần nhất. Nếu quá 3 giờ chưa có dữ liệu mới, XN đó được đánh dấu "cũ".
- Một tổ, một ngày có 2 mã hàng thì hiện 2 dòng. Nhiều dòng Bravo8 có cùng mã hàng thì được cộng lại.
- Ý nghĩa các trạng thái:
  - **Khớp**: chênh lệch bằng 0.
  - **Lệch nhỏ**: chênh lệch không vượt ngưỡng % (chỉnh được trên trang).
  - **Lệch**: chênh lệch vượt ngưỡng.
  - **Thiếu chuyền treo**: Bravo8 có số, chuyền treo không có.
  - **Thiếu Bravo8**: ngược lại.
- Chỉ những tổ có dữ liệu chuyền treo trong 60 ngày gần nhất mới được đưa vào đối chiếu. Các tổ may thường không xuất hiện.

## Xử lý sự cố

| Hiện tượng | Nguyên nhân thường gặp |
|---|---|
| Script báo `403 API key không hợp lệ` | `B8_COMPARE_API_KEY` khác `HANGING_OUTPUT_API_KEY`, hoặc bên general-dept chưa đặt key |
| Script báo `timed out` / `connection refused` | Firewall đang chặn port 8012, hoặc sai IP trong `B8_COMPARE_API_URL` |
| Cả tổ luôn ở trạng thái "Thiếu chuyền treo" | MONo của tổ chưa có trong `tPlanMaster`, hoặc MONo chưa cấu hình cụm 6 và cũng không có trạm StRole=13 |
| Dòng chuyền treo nằm ở tổ không có trong Bravo8 (ví dụ `U2 - L22`), Bravo8 thì báo "Thiếu chuyền treo" | `LineNo` trong `tPlanMaster` không khớp với số tổ nào trong cột `to` của Bravo8 (ví dụ đang nhập số line vật lý) |
| Dòng ở tổ `U2 - ?` | MONo trong `tPlanMaster` chưa có `LineNo` |
| Đơn vị hiển thị là `XN` | Server chưa đặt `APP_UNIT` / `QLCL_DON_VI` |
