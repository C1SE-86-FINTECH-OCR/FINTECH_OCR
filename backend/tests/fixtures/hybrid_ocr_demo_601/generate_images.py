"""Generate original synthetic receipt images. No OCR, network or database."""
import argparse
import json
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent
BACKGROUND = 'white'


def money(value):
    return f'{value:,}'.replace(',', '.')


def generate(font_path):
    data = json.loads((HERE / 'expected.json').read_text(encoding='utf-8'))
    image = Image.new('RGB', (1040, 445), BACKGROUND)
    draw = ImageDraw.Draw(image)
    title = ImageFont.truetype(str(font_path), 38)
    body = ImageFont.truetype(str(font_path), 32)
    header = ImageFont.truetype(str(font_path), 28)
    text_color = '#171717'

    for y, text in (
        (22, data['seller_name']),
        (78, 'HÓA ĐƠN BÁN HÀNG'),
        (134, f"Mã hóa đơn: {data['invoice_number']}"),
    ):
        draw.text((520, y), text, font=title if y < 100 else body, fill=text_color, anchor='mt')

    columns = (44, 380, 489, 632, 820)
    for x, text in zip(columns, ('Tên hàng', 'SL', 'DVT', 'Giá', 'Thành tiền'), strict=True):
        draw.text((x, 201), text, font=header, fill=text_color, anchor='lt')
    draw.line((44, 238, 996, 238), fill='#aaaaaa', width=1)

    ambiguous_regions = []
    for y, item in zip((255, 315), data['items'], strict=True):
        values = (
            item['description'], str(item['quantity']), item['unit'],
            money(item['unit_price']), money(item['amount']),
        )
        for x, key, value in zip(columns, ('description', 'quantity', 'unit', 'unit_price', 'amount'),
                                 values, strict=True):
            draw.text((x, y), value, font=body, fill=text_color, anchor='lt')
            if item['line_no'] == 1 and key in ('description', 'unit'):
                left, top, right, bottom = draw.textbbox((x, y), value, font=body, anchor='lt')
                ambiguous_regions.append((left - 5, top - 5, right + 5, bottom + 5))
    draw.line((44, 366, 996, 366), fill='#aaaaaa', width=1)
    draw.text((44, 386), 'Tổng thanh toán', font=body, fill=text_color, anchor='lt')
    draw.text((820, 386), money(data['total_amount']), font=body, fill=text_color, anchor='lt')
    image.save(HERE / 'demo_601_clear.png')

    ambiguous = image.copy()
    ambiguous_draw = ImageDraw.Draw(ambiguous)
    amount_header_position = (columns[-1], 201)
    amount_header_box = draw.textbbox(amount_header_position, 'Thành tiền', font=header, anchor='lt')
    ambiguous_draw.rectangle(amount_header_box, fill=BACKGROUND)
    ambiguous_draw.text(amount_header_position, 'Thành', font=header, fill=text_color, anchor='lt')
    for box in ambiguous_regions:
        crop = image.crop(box).filter(ImageFilter.GaussianBlur(radius=0.8))
        lightened = Image.blend(crop, Image.new(crop.mode, crop.size, BACKGROUND), 0.24)
        ambiguous.paste(lightened, box)
    ambiguous.save(HERE / 'demo_601_ambiguous.png')


def main():
    default_font = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Fonts' / 'arial.ttf'
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--font', type=Path, default=default_font, help='Local TrueType font with Vietnamese support')
    args = parser.parse_args()
    if not args.font.is_file():
        parser.error('Font not found. Supply --font with a local Vietnamese-capable TrueType font.')
    generate(args.font)
    print('Saved demo_601_clear.png and demo_601_ambiguous.png beside this script.')


if __name__ == '__main__':
    main()
