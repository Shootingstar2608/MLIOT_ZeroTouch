# Test của module B (tài liệu và hình ảnh)

```bash
python -m pytest tests/documents -q -rs
```

Không cần API key, Docker hay task của BTC. `FakeTaskContext` chạy **thật** các script mà
provider gửi vào container, với một thư mục tạm thay cho `/app`; chỉ model là giả.
Fixture PDF/PNG được tạo trong `builders.py` bằng thư viện chuẩn.

Test đọc PDF thật chạy với hai backend, thiếu backend nào thì bỏ qua backend đó. `-rs` in lý do.
Để chạy đủ, cài `poppler-utils` và:

```bash
python -m pip install 'pypdfium2>=4.30,<6' 'pillow>=9,<14'
```

| Fixture bắt buộc trong spec | Test |
|---|---|
| PDF có text | `test_text_pdf_keeps_vietnamese_leading_zeros_and_page_source` |
| PDF scan | `test_scanned_page_is_rendered_and_read_by_vision` |
| Ảnh có dấu ✓/✗ | `test_marks_source_and_uncertainty_survive` |
| Dữ liệu bị gạch | `test_crossed_out_text_needs_visual_mode` |
| Vùng mờ | `test_unreported_gap_is_still_marked_uncertain` |
| Đọc sai mà không báo | `test_verify_enlarges_and_reports_silent_misreadings`, `test_differences_name_the_field_and_ignore_layout` |
| Nhiều trang | `test_long_document_is_paged_and_out_of_range_is_explicit` |
| Vượt page limit | `test_bad_arguments_never_reach_the_container`, `test_schema_limits_block_execution` |

Vì model là giả, bộ test này kiểm tra việc điều phối và giữ thông tin, **không** đo độ chính xác
khi đọc ảnh. Kết quả với model thật nằm trong `kit/team_agent/documents/README.md`.
