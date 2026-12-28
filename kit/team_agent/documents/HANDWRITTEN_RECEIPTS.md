# Đọc phiếu thu viết tay

Người phụ trách: Quỳnh Anh (B). Đo ngày 28–29/12/2026 bằng V Swift.

## Tóm tắt

Harness đọc mỗi phiếu ở ba góc nhìn, so kết quả với nhau rồi mới ghi CSV. Trên 8 phiếu viết tay của kit:

| | Trường đúng | Lượt đúng trọn bài |
|---|---:|---:|
| Luồng cũ trên `main` | 91/105 (86,7%) | 0/8 |
| **Luồng mới** | **120/120 (100%)** | **9/9** |

**100% này không bảo đảm cho phiếu mới.** Cách làm được chỉnh trên chính 8 phiếu dùng để đo, và kit không
có phiếu viết tay nào khác để kiểm tra độc lập. Đây cũng không phải điểm của BTC.

## Dùng cho bài nào

Bài yêu cầu nhập ảnh trong `/app/files/phieu_thu/` vào `/app/output/phieu_thu.csv` với 5 cột: `so_phieu`,
`ngay`, `nguoi_nop`, `so_tien`, `ly_do`. Harness nhận ra bài theo nội dung đề, không theo task ID, nên không
cần bật gì thêm.

## Cách hoạt động

1. **Đọc ba góc nhìn của từng ảnh**, ở `temperature=0`:

   | Góc nhìn | Ảnh gửi đi |
   |---|---|
   | `enlarged` | Cả ảnh, phóng to tới 1900 px |
   | `original` | Cả ảnh, cỡ gốc |
   | `middle` | Phần giữa (17%–75% chiều cao), phóng to; bỏ tiêu đề và chữ ký |

2. **Bỏ phiếu theo từng trường.** Bằng phiếu thì ưu tiên `enlarged`. Số phiếu và ngày sai định dạng bị loại
   trước khi bỏ phiếu.
3. **Tính số tiền bằng code.** Model chỉ chép nguyên văn phần viết bằng chữ; `money_from_words` đổi ra số. Đề quy
   định lấy theo phần chữ khi số và chữ khác nhau. Gặp từ lạ thì hàm trả `None`, không đoán.
4. **Chọn lại "lý do nộp" khi các bản đọc lệch nhau.** Model ghép thành một cụm tự nhiên và chỉ được dùng từ đã xuất
   hiện trong các bản đọc. Bước này không gửi ảnh: khi thấy ảnh, model lại chọn "biên" thay cho "tiền".

Ví dụ: ba bản đọc gồm "Thu **biên** hợp tác kinh doanh" và "Thu **tiền** hợp tác kinh doanh" cho kết quả
"Thu tiền hợp tác kinh doanh".

## Khi gặp lỗi

| Tình huống | Cách xử lý |
|---|---|
| Một lượt đọc lỗi (429, hết giờ, JSON hỏng) | Xếp cuối hàng và thử lại một lần; các bản đọc đã có được giữ |
| Có ảnh chưa đọc được lần nào | Trả lỗi gốc; nếu là `RateLimitError` thì kit tự chạy lại bài |
| Còn dưới 120 giây | Bỏ các góc nhìn phụ; ảnh nào chưa đọc vẫn được đọc một lần |
| Một trường không có bản đọc nào dùng được | Báo `ValueError`; harness chuyển cho agent chung xử lý |

## Từng bước đóng góp bao nhiêu

| Cách làm | Trường đúng | Lượt đúng trọn bài |
|---|---:|---:|
| Luồng cũ | 91/105 | 0/8 |
| Luồng cũ, `temperature=0` | 108/120 | 3/9 |
| Đọc từng ảnh phóng to, tính tiền bằng code | 114/120 | 6/9 |
| Thêm bỏ phiếu ba góc nhìn | 116/120 | 6/9 |
| Thêm bước chọn lại lý do nộp | 120/120 | 9/9 |

Ba dòng cuối đo bằng bản thử. Code trong nhánh này được đo lại riêng và cũng đạt 120/120.

**Cách đo:** 3 bài (8 phiếu), mỗi bài 3 lượt, 5 trường mỗi phiếu. Đáp án ghi tay từ ảnh gốc trước khi chạy model.
Một trường chỉ đúng khi khớp cả dấu, không phân biệt hoa thường. Luồng cũ thiếu một lượt vì lỗi gọi model.

## Chi phí

- Khoảng 11.000–16.000 token và 46–181 giây mỗi bài, gồm cả thời gian chờ do gateway chặn tốc độ.
- 3–4 lượt gọi mỗi phiếu. Trong 9 lượt đo có 43 lần bị chặn (429) và 1 lần hết giờ, nhưng cả 9 lượt đều hoàn tất.
- Trước khi thêm bước thử lại, 4/9 lượt bị hỏng vì các lỗi này.

## Giới hạn

- Chưa chạy trong Docker và chưa có điểm Portal. Chưa xác nhận việc cài Pillow trong container.
- Có thể sửa nhầm một lý do hợp lệ nhưng ít gặp, nếu các bản đọc lệch nhau ở đúng chỗ đó.
- Nếu mọi góc nhìn cùng đọc sai giống nhau thì không phát hiện được.
- Không đọc địa chỉ và quyển số, vì đề không yêu cầu.

## File thay đổi

| File | Thay đổi | Người phụ trách |
|---|---|---|
| `documents/handwritten_receipts.py` | Mới: toàn bộ phần đọc | B |
| `files/receipt_reports.py` | Gọi hàm mới, bỏ phần đọc viết tay cũ; hóa đơn in giữ nguyên | C, **cần Khánh xem** |
| `model_client.py` | `complete()` nhận thêm `temperature`; không truyền thì như cũ | A, **cần nhóm trưởng xem** |

## Chạy test

```bash
python -m pytest tests/documents/test_handwritten_receipts.py -q
```

Test dùng phiếu tự tạo và model giả, không gọi gateway.
