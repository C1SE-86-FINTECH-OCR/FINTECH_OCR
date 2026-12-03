# Fixture tổng hợp DEMO-601

Hai ảnh PNG và `expected.json` dùng để kiểm tra cục bộ OCR bán lẻ. Có thể tạo lại ảnh bằng `generate_images.py` và xem bằng chứng OCR bằng `inspect_ocr.py`. Công cụ kiểm tra dùng pipeline `current` với `allow_llm=False`.

Các ca Gemini mock và PostgreSQL cô lập dùng bộ test riêng trong `backend/tests`. Xem `../../HYBRID_OCR_POSTGRES.md` để thiết lập database thử nghiệm.
