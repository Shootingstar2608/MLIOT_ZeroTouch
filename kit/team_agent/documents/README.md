# Module B: tài liệu và hình ảnh (Quỳnh Anh)

Cung cấp hai tool cho agent: `doc_read_pdf` và `doc_read_image`. Nguyên tắc chung:
mỗi nội dung đều biết lấy từ trang nào, bằng cách nào, và phần không chắc phải được nêu ra.

## Kế hoạch và trạng thái

| Mốc trong spec | Nội dung | Trạng thái (24/12/2026) |
|---|---|---|
| PR 1, 23/12 | PDF text, provenance theo trang | Xong, có test |
| PR 2, 24/12 | PDF scan và ảnh qua `ctx.vision` | Xong, có test và thử gateway thật |
| PR 3, 26/12 | Crop, dấu ✓/✗, chữ bị gạch, uncertainty | Xong phần tool; chữ viết tay đạt khoảng 86% số trường |
| PR 3 | Hiệu lực văn bản (bản nào còn áp dụng) | Chưa làm |
| Nghiệm thu | Chạy trong container bằng `track2 run` | **Chưa làm**, máy phát triển chưa có Docker |

## Cách dùng

### `doc_read_pdf(path, pages?, visual?)`

| Tham số | Ý nghĩa |
|---|---|
| `path` | Đường dẫn tuyệt đối trong `/app` hoặc `/tmp` |
| `pages` | Danh sách trang, tính từ 1, tối đa 10. Bỏ trống thì đọc 10 trang đầu |
| `visual` | `true` để xem ảnh cả những trang đã có text |

Kết quả:

| Trường | Ý nghĩa |
|---|---|
| `source`, `total_pages`, `backend` | Tệp nguồn, tổng số trang, công cụ đã dùng |
| `text` | Nội dung, mỗi phần mở đầu bằng `[Trang N \| text_layer]` hoặc `[Trang N \| vision]` |
| `pages` | Metadata từng trang: `methods`, `embedded_images`, `truncated` |
| `visual_notes` | Vì sao một trang được đọc bằng ảnh, hoặc trang có ảnh chưa xem |
| `uncertain_fields` | Phần không chắc, kèm số trang. Không dùng như dữ liệu đã xác nhận |
| `next_pages`, `unread_count` | Trang chưa đọc; gọi lại tool với các trang này |

### `doc_read_image(path, prompt, crop?)`

`crop` là `[trái, trên, phải, dưới]` theo pixel của ảnh gốc sau khi đã xoay đúng chiều.
Vùng nhỏ được phóng to tối đa 3 lần. Kết quả gồm `source`, `text`, `uncertain_fields`
và `image` (kích thước gốc, kích thước đã gửi, vùng crop).

Quy ước trong nội dung đọc từ ảnh: `[gạch: ...]`, `[dấu: ...]`, `[chữ ký: ...]`,
`[trống]`, `[không rõ]`.

## Cách hoạt động

1. Kiểm tra đường dẫn trên host, rồi kiểm tra lại trong container sau khi giải symlink.
2. Đọc lớp text từng trang bằng `poppler-utils`; nếu không có thì dùng `pypdfium2`.
3. Chuyển trang sang vision khi: không có text, text lỗi mã, hoặc trang có ảnh mà
   dưới 100 ký tự.
4. Render JPEG cạnh dài 1900 px, gọi `ctx.vision` cho từng trang.
5. Cắt nội dung theo kích thước JSON để không vượt giới hạn 16.000 ký tự của core.

| File | Vai trò |
|---|---|
| `__init__.py` | Đăng ký tool, schema, đổi lỗi thành `ToolResult.failure` |
| `pdf_reader.py` | Đọc PDF, chọn text hay vision, giới hạn trang |
| `image_reader.py` | Nạp ảnh, xoay EXIF, crop, thu/phóng |
| `_vision.py` | Quy tắc chép, giữ tín hiệu không chắc, cắt nội dung |
| `_runtime.py` | Chạy script cố định trong container, mã lỗi |

### Giới hạn

| Giới hạn | Giá trị | Lý do |
|---|---|---|
| Trang mỗi lần gọi | 10 | Kích thước kết quả |
| Trang vision mỗi lần gọi | 8 | Ban đầu là 4, nhưng nhiều PDF trong kit có 5 trang và có tệp để con dấu quyết định ở trang 5 |
| Không bắt đầu thêm trang vision | sau 70 giây, hoặc khi task còn dưới 30 giây | Tránh timeout làm mất phần đã đọc |
| Timeout tool | PDF 150 giây, ảnh 100 giây | |

### Lỗi

- Đầu vào: `INVALID_PATH`, `PATH_NOT_ALLOWED`, `FILE_NOT_FOUND`, `NOT_A_FILE`,
  `FILE_TOO_LARGE`, `NOT_A_PDF`, `NOT_AN_IMAGE`, `INVALID_PDF`, `PDF_ENCRYPTED`,
  `INVALID_PAGES`, `PAGE_LIMIT`, `PAGE_OUT_OF_RANGE`, `INVALID_CROP`,
  `CROP_OUT_OF_RANGE`, `INVALID_PROMPT`, `INVALID_IMAGE`.
- Môi trường: `DEPENDENCY_MISSING`, `TASK_COMMAND_FAILED`, `INVALID_HELPER_OUTPUT`,
  `RESPONSE_TOO_LARGE`, `DOCUMENT_ERROR`.
- Model: `VISION_INVALID` (thử lại được). Với PDF, một trang lỗi không làm mất trang khác.
- Lỗi API hạ tầng và hết giờ được chuyển nguyên cho core, đúng quy ước mục 3 của spec.

## Phụ thuộc trong container

Theo metadata công khai của image `track2-env-base` (digest trong `kit/IMAGES.txt`), image có
Python 3.12 và `poppler-utils`, nên đọc PDF không cần cài thêm. Lệnh build không cài Pillow.
Pillow chỉ cần khi crop, ảnh có EXIF, ảnh quá 1900 px, hoặc định dạng khác PNG/JPEG;
khi đó tool cài bằng `pip` vào `/tmp/team_agent_doc_deps`, không đụng Python của task.
Không dùng mô hình OCR nào ngoài model VNPT.

## Bằng chứng

### Tầng 1: test offline (24/12/2026)

| Môi trường | Kết quả `tests/documents` |
|---|---|
| Có poppler, không có Pillow | 25 passed, 9 skipped |
| Có poppler, pypdfium2 và Pillow | 33 passed, 1 skipped |
| Không có công cụ PDF nào | 18 passed, 16 skipped |

Toàn bộ repo trên nhánh này: 48 passed, 9 skipped.

### Tầng 2a: PDF đầu vào của kit, chạy trên host, model giả

| Chỉ số | poppler | pypdfium2 |
|---|---:|---:|
| PDF đọc được / tổng | 402 / 402 | 402 / 402 |
| Tổng số trang | 1.095 | 1.095 |
| PDF còn trang chưa đọc khi giới hạn là 4 trang vision | 43 | 43 |

Ít nhất 893 trang (82%) cần vision. Đây là kiểm tra đọc được tệp, không phải độ chính xác.

### Tầng 2b: gateway VNPT thật, chạy trên host

Đối chiếu bằng mắt với ảnh gốc, mỗi mẫu một lượt:

| Mẫu | Model | Kết quả | Token | Giây |
|---|---|---|---:|---:|
| Thông báo in có bảng (example d5) | V Swift | Đúng toàn bộ | 908 | 1,7 |
| PDF scan 5 trang (public d3) | V Swift | Trang 5 có ✓, ✗ và chữ bị gạch: đọc đúng | 9.882 | 24,2 |
| Phiếu thu viết tay (public d4) | V Swift | **Sai địa chỉ: "số 12" thành "số 14", không báo**; lý do nộp sai nhẹ, có báo | 1.182 | 3,0 |
| Cùng phiếu, crop vùng lý do nộp | V Swift | Đọc đúng lý do nộp | 495 | 6,1 |
| Cùng phiếu | V Pro | Đúng số 12; "Thành Công" thành "Thanh Công", có báo; bỏ sót chữ "tiền", không báo | 1.176 | 7,0 |
| Cùng phiếu | V Flash | Hết giờ sau 45 giây | – | 45,7 |

Đây là lần thử ban đầu; số đo dùng để so sánh nằm ở mục dưới.

### Tầng 2c: bộ đo độ chính xác qua gateway (24–25/12/2026)

24 ảnh của kit Public, 206 trường, mỗi model đọc mỗi ảnh hai lượt. Đáp án ghi tay từ ảnh gốc trước
khi chạy model. Một trường chỉ đúng khi khớp trọn vẹn, kể cả dấu; sai một dấu cũng tính là sai.

| Nhóm (số ảnh) | V Swift | V Pro |
|---|---:|---:|
| Phiếu viết tay (8) | 138/160 (86,2%) | 138/160 (86,2%) |
| Hóa đơn in (6) | 108/114 (94,7%) | 111/114 (97,4%) |
| Bảng, chứng từ (4) | 82/82 (100%) | 79/82 (96,3%) |
| Biểu mẫu, dấu ✓/✗, chữ gạch (6) | 54/56 (96,4%) | 52/56 (92,9%) |
| **Tổng** | **382/412 (92,7%)** | **380/412 (92,2%)** |
| Lượt đọc đúng mọi trường | 26/48 | 26/48 |
| Trường sai trong ảnh không có cảnh báo nào | 29/30 | 24/32 |
| Ảnh có lỗi khác nhau giữa hai lượt | 4/24 | 10/24 |
| Thời gian trung vị | 3,7 giây | 5,4 giây |

- Hai model gần như ngang nhau; mẫu này không đủ để nói model nào tốt hơn.
- Đọc lại cùng ảnh bằng cùng model ít có ích: trong 15 trường V Swift sai ở lượt đầu, lượt hai chỉ
  đúng 3. V Pro đọc đúng 8 trong 15 trường đó, nên so hai model bắt được nhiều lỗi hơn.
- Có lượt V Pro đọc sai cả số tiền lẫn phần bằng chữ theo cùng một hướng, không cảnh báo. So số với
  chữ trong cùng một lượt đọc không bắt được lỗi này.
- Gateway trả HTTP 429 cho 126 lượt gọi khi chạy song song; các lượt này được chạy lại chậm hơn và
  không tính vào điểm.
- Đây không phải điểm của BTC. Bộ đo chưa gồm PDF nhiều trang và chưa đo việc đọc lại bằng crop.

Ảnh, đáp án và script nằm ở `artifacts/vision_eval/` trên máy phát triển. Thư mục này không vào Git
vì chứa nội dung task kit.

### Chưa kiểm chứng

- Chưa chạy trong container, chưa chạy example grader, chưa có điểm Public hay Portal.
- Chưa kiểm tra việc cài Pillow bằng pip bên trong container.

## Rủi ro còn lại

- `uncertain_fields` rỗng **không có nghĩa là đúng**, nhất là với chữ viết tay. Số tiền, mã,
  tên và ngày quan trọng cần đọc lại bằng crop rồi so sánh.
- Lớp text không thể hiện chữ bị gạch, dấu tick vẽ tay hay con dấu. Chỉ trang có ảnh nhúng mới
  được cảnh báo; nét vẽ vector thì không. Dùng `visual=true` khi đề nhắc tới các dấu này.
- `text_layer` là chữ có sẵn trong PDF; nếu là lớp OCR cũ thì cũng có thể sai.
- Ảnh nhiều khung (TIFF/GIF) chỉ đọc khung đầu và có cảnh báo.

## Cần nhóm trưởng (A) xem

1. **Chọn model cho vision.** `model_client.vision` luôn dùng model đầu tiên trong
   `VNPTAI_MODELS`. Đổi sang V Pro không cải thiện chữ viết tay trong bộ đo; muốn đối chiếu hai
   model thì `ctx.vision` cần cho phép chọn model.
2. **Lỗi mạng khi gọi vision làm dừng cả task**, vì registry chuyển tiếp `APIError`. Khi thử đã
   gặp `APIConnectionError`, `APITimeoutError` và HTTP 429 do gọi quá nhanh. Cần quyết định có retry ở core hay không.
3. **Dependency cho CI** (không tự sửa `pyproject.toml`): thêm `pypdfium2` và `pillow` vào nhóm
   `dev`, hoặc cài `poppler-utils`. Nếu không, CI sẽ bỏ qua phần lớn test chạy PDF thật.
4. **Xung đột tên test khi ghép nhánh:** `tests/web` và `tests/desktop` đều có
   `test_provider.py` nhưng không có `__init__.py`, nên pytest báo `import file mismatch`.
   Thêm `__init__.py` vào hai thư mục là đủ. Tên các tool của bốn provider không trùng nhau.
