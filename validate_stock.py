#!/usr/bin/env python3
"""Проверка выгрузки остатков склада к закупке.

    python validate_stock.py <файл.csv>

Читает выгрузку в CSV (UTF-8, разделитель — запятая, первая строка — заголовок)
и формирует отдельный HTML-отчёт. Исходный CSV не меняется.

Отчёт пишется в папку out рядом со скриптом под именем <имя выгрузки>_report.html
и выводится путь к нему. При повторном запуске отчёт для этого файла заменяется.

Отчёт нельзя использовать для закупки, если есть ошибка файла: файл не читается,
заголовок неполный, дата среза отсутствует, не календарная или дат несколько.

Коды возврата: 0 — отчёт сформирован, 2 — ошибка файла, 1 — неверный вызов.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import io
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

COLUMNS = ['snapshot_date', 'item_id', 'item_name', 'category', 'zone', 'unit',
           'quantity', 'reorder_level', 'last_movement', 'storage_bin']
ZONES = {'dry': 'сухой склад', 'care': 'зона ухода'}
UNITS = ('упак.', 'шт.', 'кг', 'л', 'рул.', 'компл.')
# Свободный текст: достаточно, чтобы поле было заполнено; пробелы по краям отбрасываются.
FREE_TEXT = ('item_name', 'category', 'storage_bin')
BLANK_REASON = {
    'item_id': 'код не заполнен, поле обязательное',
    'item_name': 'название не заполнено, поле обязательное',
    'category': 'категория не заполнена, поле обязательное',
    'storage_bin': 'ячейка не заполнена, поле обязательное',
}
DATE_RE = re.compile(r'\d{4}-\d{2}-\d{2}')
UINT_RE = re.compile(r'\d+')
NEG_RE = re.compile(r'-\d+')

# Отчёты пишутся только в эту папку; имя файла берётся из имени выгрузки.
REPORT_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'out')


class FileError(Exception):
    """Файл нельзя прочитать как выгрузку; причина показывается на уровне файла."""


@dataclass
class Remark:
    line: int      # строка CSV; заголовок — строка 1
    code: str      # исходный код товара
    name: str      # исходное название
    field: str     # имя столбца; 'item_id + zone' у повтора, '(строка)' у структуры
    value: str     # исходное значение
    reason: str


@dataclass
class Row:
    line: int
    cells: dict
    qty: int = None       # распознанный остаток или None
    minimum: int = None   # распознанный минимум или None
    remarks: list = field(default_factory=list)

    @property
    def passed(self):
        return not self.remarks


@dataclass
class Result:
    file_name: str
    file_errors: list = field(default_factory=list)   # непустой список = отчёт для закупки непригоден
    snapshot_date: str = None
    rows: list = field(default_factory=list)

    @property
    def usable(self):
        return not self.file_errors


# ---------- Чтение и проверка ----------

def parse_date(value):
    """Календарная дата в формате ГГГГ-ММ-ДД или None."""
    if not DATE_RE.fullmatch(value):
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        return None


def resolve_input(raw_path):
    """Абсолютный нормализованный путь существующего файла."""
    path = os.path.realpath(raw_path)
    if '..' in Path(path).parts or not os.path.isfile(path):
        raise FileError(f'Файл не найден: {raw_path}')
    return path


def load_table(path):
    """Возвращает (число столбцов, заголовок, [(номер строки, ячейки)]).

    Пустые строки пропускаются. Номер считается от начала файла, поэтому
    совпадает с номером строки в CSV, где заголовок — первая.
    """
    try:
        with open(path, 'rb') as fh:
            data = fh.read()
    except OSError as exc:
        raise FileError(f'Файл не читается: {path} ({exc.strerror or exc})')

    if data[:2] in (b'\xff\xfe', b'\xfe\xff'):
        raise FileError('Файл в кодировке UTF-16, ожидается UTF-8.')
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise FileError('Файл не в кодировке UTF-8: сохраните выгрузку в UTF-8 и повторите.')
    if '\x00' in text:
        raise FileError('Файл похож на двоичную кодировку (UTF-16), ожидается UTF-8.')

    reader = csv.reader(io.StringIO(text, newline=''))
    records = []
    try:
        while True:
            start = reader.line_num + 1
            try:
                cells = next(reader)
            except StopIteration:
                break
            if any(cell.strip() for cell in cells):
                records.append((start, cells))
    except csv.Error as exc:
        raise FileError(f'Файл не разобрался как CSV (строка {reader.line_num}): {exc}')

    if not records:
        raise FileError('Файл пуст: нет строки заголовка.')
    first = records[0]
    return len(first[1]), [cell.strip() for cell in first[1]], records[1:]


def edge_ws(value):
    return ' (записано с пробелами по краям)' if value != value.strip() else ''


def mixed_hint(value):
    """Подсказка для значений вроде «cаre», где смешаны латинские и кириллические буквы."""
    latin = sorted({ch for ch in value if 'a' <= ch <= 'z' or 'A' <= ch <= 'Z'})
    cyrillic = sorted({ch for ch in value if 'а' <= ch <= 'я' or 'А' <= ch <= 'Я'})
    if not (latin and cyrillic):
        return ''
    return (' (смешаны алфавиты: латинские ' + ', '.join(f'«{ch}»' for ch in latin)
            + ', кириллические ' + ', '.join(f'«{ch}»' for ch in cyrillic) + ')')


def check_fields(row, snapshot):
    """Замечания к полям строки; в поле не больше одного замечания."""
    c = row.cells

    def add(name, reason):
        row.remarks.append(Remark(row.line, c['item_id'], c['item_name'], name, c[name], reason))

    for name in ('item_id', 'item_name', 'category'):
        if not c[name].strip():
            add(name, BLANK_REASON[name])
    if c['item_id'] != c['item_id'].strip():
        add('item_id', 'код записан с пробелами по краям, нужно убрать')

    for name, label, allowed in (('zone', 'зона', ZONES), ('unit', 'единица', UNITS)):
        value = c[name]
        if not value.strip():
            add(name, f'{label} не заполнена, допустимы: ' + ', '.join(allowed))
        elif value not in allowed:
            add(name, f'{label} не из списка, допустимы: ' + ', '.join(allowed)
                + mixed_hint(value) + edge_ws(value))

    for name, label, attr in (('quantity', 'остаток', 'qty'),
                              ('reorder_level', 'минимальный остаток', 'minimum')):
        value = c[name]
        if not value.strip():
            add(name, f'{label} не заполнен, нужно уточнить')
        elif UINT_RE.fullmatch(value):
            setattr(row, attr, int(value))
        elif NEG_RE.fullmatch(value):
            add(name, f'{label} отрицательный')
        else:
            add(name, f'{label} не целое неотрицательное число' + edge_ws(value))

    value = c['last_movement']
    if value.strip():  # пустая ячейка допустима: истории нет
        date = parse_date(value)
        if date is None:
            add('last_movement', 'дата последней операции не календарная, ожидается ГГГГ-ММ-ДД'
                + edge_ws(value))
        elif snapshot and date > snapshot:
            add('last_movement', f'дата последней операции позже даты среза {snapshot.isoformat()}')

    if not c['storage_bin'].strip():
        add('storage_bin', BLANK_REASON['storage_bin'])


def tail_text(n, shown=5):
    return f' и ещё {n - shown}' if n > shown else ''


def validate(raw_path):
    """Проверяет выгрузку. Причины на уровне файла складывает в result.file_errors."""
    result = Result(file_name=os.path.basename(raw_path))
    try:
        width, header, records = load_table(resolve_input(raw_path))
    except FileError as exc:
        result.file_errors.append(str(exc))
        return result

    missing = [name for name in COLUMNS if name not in header]
    doubled = [name for name, n in Counter(header).items() if n > 1]
    if missing:
        result.file_errors.append('Заголовок неполный: нет столбцов ' + ', '.join(missing) + '.')
    if doubled:
        result.file_errors.append('В заголовке повторяются столбцы ' + ', '.join(doubled) + '.')
    if not records:
        result.file_errors.append('В файле нет записей после заголовка.')
    if result.file_errors:
        return result

    def cell(cells, name):
        index = header.index(name)
        return cells[index] if index < len(cells) else ''

    # Дата среза: одна на весь файл, иначе отчёт для закупки непригоден.
    dates, problems = {}, []
    for line_no, cells in records:
        value = cell(cells, 'snapshot_date')
        if not value.strip():
            problems.append(f'строка {line_no}: дата среза отсутствует')
        elif parse_date(value) is None:
            problems.append(f'строка {line_no}: дата среза не календарная' + edge_ws(value))
        else:
            dates.setdefault(value, []).append(line_no)
    if problems:
        result.file_errors.append('Дата среза: ' + '; '.join(problems[:10])
                                  + tail_text(len(problems), 10))
    if len(dates) > 1:
        parts = []
        for value, lines in dates.items():
            shown = ', '.join(str(n) for n in lines[:5]) + tail_text(len(lines))
            parts.append(f'{value} — строки {shown}')
        result.file_errors.append('В файле несколько дат среза: ' + '; '.join(parts)
                                  + '. Запросите правильную выгрузку.')
    if len(dates) == 1:
        result.snapshot_date = next(iter(dates))
    if result.file_errors:
        return result

    snapshot = parse_date(result.snapshot_date)
    first_seen = {}   # (код, зона) -> строка первого появления
    for line_no, cells in records:
        row = Row(line_no, {name: cell(cells, name) for name in COLUMNS})
        for name in FREE_TEXT:
            row.cells[name] = row.cells[name].strip()
        if len(cells) != width:
            if len(cells) < width:
                extra = f'в строке {len(cells)} значений вместо {width}: недостающие прочитаны как пустые'
            else:
                extra = f'в строке {len(cells)} значений вместо {width}: лишние не учитывались'
            shown = ', '.join(cells) if len(cells) < width else ', '.join(cells[width:])
            row.remarks.append(Remark(line_no, row.cells['item_id'], row.cells['item_name'],
                                      '(строка)', shown, extra))
        check_fields(row, snapshot)

        # Пара ищется, если код заполнен и зона допустима, даже при других замечаниях.
        code, zone = row.cells['item_id'], row.cells['zone']
        if code and zone in ZONES:
            if (code, zone) in first_seen:
                row.remarks.append(Remark(line_no, code, row.cells['item_name'], 'item_id + zone',
                                          f'{code} + {zone}',
                                          f'повтор пары код + зона: впервые в строке {first_seen[code, zone]}'))
            else:
                first_seen[code, zone] = line_no
        result.rows.append(row)
    return result


def tally(rows, key):
    """По значению поля: [корректные, остаток 0 при минимуме > 0, ненулевые ниже минимума]."""
    counts = {}
    for row in rows:
        if row.passed:
            cell = counts.setdefault(row.cells[key], [0, 0, 0])
            cell[0] += 1
            if row.qty == 0 and row.minimum > 0:
                cell[1] += 1
            elif 0 < row.qty < row.minimum:
                cell[2] += 1
    return counts


# ---------- HTML-отчёт ----------

CSS = """
body { margin: 0; padding: 24px; background: #f3f5f8; color: #1f2933;
       font: 15px/1.45 "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }
.page { max-width: 1100px; margin: 0 auto; background: #fff; padding: 28px 32px;
        border: 1px solid #d9e2ec; border-radius: 10px; }
h1 { margin: 0; font-size: 26px; }
h2 { margin: 28px 0 8px; font-size: 20px; break-after: avoid; }
h3 { margin: 18px 0 4px; font-size: 16px; }
.sub { margin: 4px 0 0; color: #616e7c; }
.note { margin: 0 0 8px; color: #3e4c59; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; margin: 18px 0 10px; }
.tile { border: 1px solid #d9e2ec; border-radius: 8px; padding: 10px 12px; overflow-wrap: anywhere; }
.tile .label { font-size: 12px; color: #616e7c; text-transform: uppercase; letter-spacing: .04em; }
.tile .value { font-size: 22px; font-weight: 600; }
.banner { border: 1px solid; border-radius: 8px; padding: 12px 14px; margin: 12px 0; }
.banner.ok { background: #edf8f0; border-color: #b7dfc3; }
.banner.error { background: #fdecea; border-color: #f0b4ad; }
.banner ul { margin: 6px 0 0; padding-left: 20px; }
table { width: 100%; border-collapse: collapse; table-layout: fixed; margin-bottom: 8px; }
th, td { padding: 6px 8px; border-bottom: 1px solid #d9e2ec; text-align: left; vertical-align: top;
         overflow-wrap: anywhere; }
th { background: #eef2f6; font-weight: 600; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
th.wrap { white-space: normal; }
tr.start td { border-top: 2px solid #9fb3c8; }
tr.total td { font-weight: 600; border-top: 2px solid #9fb3c8; }
code { font-family: Consolas, "Courier New", monospace; font-size: 13px; white-space: nowrap; }
.need { font-weight: 700; white-space: nowrap; }
.blank { color: #616e7c; font-style: italic; }
.empty { color: #616e7c; font-style: italic; margin: 6px 0; }
footer { margin-top: 28px; color: #616e7c; font-size: 13px; }
@media print {
  body { background: #fff; padding: 0; font-size: 10pt; }
  .page { border: none; padding: 0; max-width: none; }
  table { font-size: 9.5pt; }
  th, td { padding: 4px 5px; }
  code { font-size: 8.5pt; }
  thead { display: table-header-group; }
  tr { break-inside: avoid; }
  h3 { break-after: avoid; }
}
"""


def esc(value):
    return html.escape(str(value), quote=True)


def show_value(value):
    """Пустая ячейка показана словом, чтобы не путать её с нулём."""
    if value == '':
        return '<span class="blank">пусто</span>'
    if not value.strip():
        return '<span class="blank">только пробелы</span>'
    return esc(value)


def plural(n, one, few, many):
    """Форма слова после числа: 1 позиция, 2 позиции, 5 позиций."""
    if n % 100 in (11, 12, 13, 14):
        return many
    if n % 10 == 1:
        return one
    return few if 2 <= n % 10 <= 4 else many


def count_text(n, one, few, many):
    return f'{n} {plural(n, one, few, many)}'


def rus_date(iso_date):
    return dt.date.fromisoformat(iso_date).strftime('%d.%m.%Y') if iso_date else 'не определена'


def table(head, widths, body):
    cols = ''.join(f'<col style="width:{w}%">' for w in widths)
    head_html = ''.join(f'<th class="{cls}">{text}</th>' for cls, text in head)
    return (f'<table><colgroup>{cols}</colgroup><thead><tr>{head_html}</tr></thead>'
            f'<tbody>{body}</tbody></table>')


def section_journal(rows, flagged, remarks):
    out = ['<section><h2>1. Что нужно сверить</h2>'
           f'<p class="note">{count_text(flagged, "строка", "строки", "строк")} на сверку, '
           f'{count_text(remarks, "замечание", "замечания", "замечаний")}. '
           'Если у строки несколько проблем, замечания к ней идут подряд. '
           'Номера строк как в CSV, заголовок — строка 1.</p>']
    if not flagged:
        out.append('<p class="empty">Замечаний нет: все строки прошли проверку.</p></section>')
        return ''.join(out)
    body = []
    for row in rows:
        if not row.remarks:
            continue
        span = f' rowspan="{len(row.remarks)}"' if len(row.remarks) > 1 else ''
        body.append(f'<tr class="start"><td{span} class="num">{row.line}</td>'
                    f'<td{span}><code>{show_value(row.cells["item_id"])}</code></td>'
                    f'<td{span}>{show_value(row.cells["item_name"])}</td>')
        for i, rem in enumerate(row.remarks):
            if i:
                body.append('<tr>')
            body.append(f'<td><code>{esc(rem.field)}</code></td><td>{show_value(rem.value)}</td>'
                        f'<td>{esc(rem.reason)}</td></tr>')
    out.append(table([('num', 'Строка'), ('', 'Код'), ('', 'Товар'), ('', 'Поле'),
                      ('', 'Исходное значение'), ('', 'Причина')],
                     [9, 10, 21, 14, 14, 32], ''.join(body)))
    out.append('</section>')
    return ''.join(out)


def need_group(title, note, rows, first_number):
    opening = f'<h3>{title}</h3><p class="note">{note}</p>'
    if not rows:
        return f'{opening}<p class="empty">Позиций нет.</p>', first_number
    body = []
    for i, row in enumerate(rows, start=first_number):
        c = row.cells
        body.append(f'<tr><td class="num">{i}</td><td>{esc(ZONES[c["zone"]])} ({esc(c["zone"])})</td>'
                    f'<td><code>{esc(c["item_id"])}</code></td><td>{esc(c["item_name"])}</td>'
                    f'<td>{esc(c["storage_bin"])}</td><td>{esc(c["unit"])}</td>'
                    f'<td class="num">{row.qty}</td><td class="num">{row.minimum}</td>'
                    f'<td class="need">{row.minimum - row.qty} {esc(c["unit"])}</td></tr>')
    out = table([('num', '№'), ('', 'Зона'), ('', 'Код'), ('', 'Товар'), ('', 'Ячейка'),
                 ('', 'Ед.'), ('num', 'Остаток'), ('num', 'Минимум'), ('', 'Пополнить')],
                [5, 16, 10, 21, 10, 8, 9, 10, 11], ''.join(body))
    return opening + out, first_number + len(rows)


def section_need(zero, below):
    first, nxt = need_group(
        f'Остаток 0 — {count_text(len(zero), "позиция", "позиции", "позиций")}',
        'Товара нет. Пополнять до минимума в первую очередь.', zero, 1)
    second, _ = need_group(
        f'Остаток ниже минимума — {count_text(len(below), "позиция", "позиции", "позиций")}',
        'Товар есть, но меньше минимума.', below, nxt)
    return ('<section><h2>2. Что пополнить</h2>'
            '<p class="note">Только позиции, прошедшие проверку, у которых остаток строго '
            'меньше минимума. «Пополнить» — сколько не хватает до минимума, в единице позиции. '
            'Если остаток ровно на минимуме, позиции здесь нет.</p>'
            + first + second + '</section>')


def summary_table(first_title, names, counts):
    body, totals = [], [0, 0, 0]
    for label, key in names:
        ok, zero, below = counts.get(key, [0, 0, 0])
        totals = [totals[0] + ok, totals[1] + zero, totals[2] + below]
        body.append(f'<tr><td>{esc(label)}</td><td class="num">{ok}</td><td class="num">{zero}</td>'
                    f'<td class="num">{below}</td><td class="num">{zero + below}</td></tr>')
    body.append(f'<tr class="total"><td>Итого</td><td class="num">{totals[0]}</td>'
                f'<td class="num">{totals[1]}</td><td class="num">{totals[2]}</td>'
                f'<td class="num">{totals[1] + totals[2]}</td></tr>')
    return table([('', first_title), ('num wrap', 'Корректных позиций'),
                  ('num wrap', 'Остаток 0 при минимуме больше 0'),
                  ('num wrap', 'Остаток больше 0, ниже минимума'),
                  ('num wrap', 'Всего к пополнению')],
                 [28, 18, 18, 18, 18], ''.join(body))


def section_summary(rows):
    by_zone, by_category = tally(rows, 'zone'), tally(rows, 'category')
    zones = [(f'{ZONES[code]} ({code})', code) for code in ZONES]
    categories = [(name, name) for name in sorted(by_category)]
    return ('<section><h2>3. Сводка для закупки</h2>'
            '<p class="note">Считаются только позиции, прошедшие проверку. Показано число '
            'позиций: остатки в штуках, килограммах и упаковках складывать нельзя.</p>'
            f'<h3>По зонам</h3>{summary_table("Зона", zones, by_zone)}'
            f'<h3>По категориям</h3>{summary_table("Категория", categories, by_category)}'
            '</section>')


def build_report(result, generated_at):
    rows = result.rows
    checked = len(rows)
    passed = sum(1 for row in rows if row.passed)
    flagged = checked - passed
    remarks = sum(len(row.remarks) for row in rows)
    shortage = [row for row in rows if row.passed and row.qty < row.minimum]
    zero = [row for row in shortage if row.qty == 0]
    below = [row for row in shortage if row.qty > 0]

    tiles = [('Дата выгрузки', rus_date(result.snapshot_date)), ('Входной файл', result.file_name)]
    legend = ''
    if result.usable:
        tiles += [('Проверено позиций', checked), ('Прошло проверку', passed),
                  ('Требуют сверки', flagged), ('Замечаний', remarks),
                  ('К пополнению', len(zero) + len(below))]
        banner = ('<div class="banner ok"><strong>Отчёт можно использовать для закупки.</strong> '
                  'В раздел 2 попали только позиции без замечаний; позиции из раздела 1 '
                  'нужно сначала сверить с сотрудниками.</div>')
        legend = ('<p class="note">Проверено — все строки выгрузки без заголовка. Прошло проверку — '
                  'строки без замечаний. Требуют сверки — строки хотя бы с одним замечанием; '
                  'у одной строки может быть несколько замечаний.</p>')
        content = (section_journal(rows, flagged, remarks) + section_need(zero, below)
                   + section_summary(rows))
    else:
        reasons = ''.join(f'<li>{esc(reason)}</li>' for reason in result.file_errors)
        banner = ('<div class="banner error"><strong>Отчёт нельзя использовать для закупки: '
                  f'ошибка файла.</strong><ul>{reasons}</ul>'
                  '<p>Разделы сверки и пополнения не сформированы.</p></div>')
        content = ''

    tiles_html = ''.join(
        f'<div class="tile"><div class="label">{esc(label)}</div>'
        f'<div class="value">{esc(value)}</div></div>' for label, value in tiles)
    return ('<!DOCTYPE html>\n<html lang="ru">\n<head>\n<meta charset="utf-8">\n'
            '<title>Остатки к закупке — проверка выгрузки</title>\n'
            f'<style>{CSS}</style>\n</head>\n<body>\n<div class="page">\n'
            '<header><h1>Остатки к закупке</h1>'
            f'<p class="sub">Проверка выгрузки склада приюта · сформировано {esc(generated_at)}</p></header>\n'
            f'<div class="tiles">{tiles_html}</div>\n{banner}\n{legend}\n{content}\n'
            f'<footer>Отчёт сформирован по файлу «{esc(result.file_name)}». '
            'Исходная выгрузка не изменялась.</footer>\n</div>\n</body>\n</html>\n')


# ---------- Запуск ----------

class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        sys.exit(f'Ошибка запуска: {message}')


def report_path_for(csv_path):
    """Отчёт лежит в папке out рядом со скриптом; от имени выгрузки берётся только имя файла."""
    name = os.path.splitext(os.path.basename(csv_path))[0] + '_report.html'
    return os.path.join(REPORT_DIR, name)


def main(argv=None):
    parser = Parser(description='Проверка выгрузки остатков склада к закупке: формирует HTML-отчёт.')
    parser.add_argument('csv_path', help='выгрузка остатков в CSV')
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(errors='replace')   # консоль Windows может не знать части символов
    except AttributeError:
        pass

    result = validate(args.csv_path)
    generated_at = dt.datetime.now().strftime('%d.%m.%Y %H:%M')
    report_path = report_path_for(args.csv_path)
    try:
        os.makedirs(REPORT_DIR, exist_ok=True)
        Path(report_path).write_text(build_report(result, generated_at), encoding='utf-8')
    except OSError as exc:
        sys.exit(f'Не удалось записать отчёт {report_path}: {exc.strerror or exc}')

    print(f'Отчёт: {report_path}')
    if result.usable:
        rows = result.rows
        passed = sum(1 for row in rows if row.passed)
        to_buy = sum(1 for row in rows if row.passed and row.qty < row.minimum)
        print(f'Проверено позиций: {len(rows)}; прошло: {passed}; требуют сверки: {len(rows) - passed}; '
              f'замечаний: {sum(len(row.remarks) for row in rows)}; к пополнению: {to_buy}')
        return 0
    print('ОШИБКА ФАЙЛА — отчёт нельзя использовать для закупки:')
    for reason in result.file_errors:
        print(f'  - {reason}')
    return 2


if __name__ == '__main__':
    sys.exit(main())
