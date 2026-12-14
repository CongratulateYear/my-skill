#!/usr/bin/env python3
"""Parse one courier notification and create a new iOS reminder."""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

LOCATION_RE = re.compile(r'东苑|西区[0-9]+|金星|七一')
PREFIX_RE = re.compile(r'^【([^】\n]+)】')
PICKUP_RE = re.compile(r'(?<![0-9-])([0-9]+-[0-9]+-[0-9]+)(?![0-9-])')
ACTION_RE = re.compile(r'取件|取货|提货|自提|送货上门|家门口|已到站|已入库|已送达|已到达|已送到|已放至|已放在|已到')
CONTEXT_RE = re.compile(r'快递|速递|物流|驿站|快件|包裹|快运|快柜|快递柜|丰巢|菜鸟|自提点|运单号|取货点|取件点|拼多多|订单|商品')
DOOR_RE = re.compile(r'(?<!不)(?<!不支持)(?<!未)(?<!可申请)(?<!如需)(?:送货上门|家门口)')
INSTRUCTION_RE = re.compile(r'(?:凭|使用|出示|核对|提供|用)([^，。；\n]{0,36}?)(?:取件|取货|提货|领取|自提)')


def get_courier_prefix(text):
    match = PREFIX_RE.match(text.strip())
    return match.group(1).strip() if match else None


def get_label(text):
    match = LOCATION_RE.search(text)
    return match.group() if match else get_courier_prefix(text)


def pickup_codes(text):
    values = PICKUP_RE.findall(text.replace('－', '-'))
    return [v for v in values if not re.fullmatch(r'(?:19|20)\d{2}-\d{1,2}-\d{1,2}', v)]


CODE_NOTICE_RE = re.compile(r'(?:取件|取货|提货|自提)码\s*(?:为|是|[：:])?\s*[A-Za-z0-9]')
DONE_RE = re.compile(r'已(?:由)?(?:本人|收件人|您|成功)?(?:取件|取货|提货|自提|签收)|(?:取件|取货|提货|签收)(?:已完成|成功)|尚未到站')


def is_courier_message(text):
    if not ACTION_RE.search(text) or DONE_RE.search(text):
        return False
    if CODE_NOTICE_RE.search(text) or pickup_codes(text):
        return True
    if re.search(r'怎么|如何|在哪|[吗呢？?]$', text):
        return False
    if not re.search(r'(?:取件|取货|提货|自提|送货上门|家门口)', text):
        return bool(CONTEXT_RE.search(text) and get_courier_prefix(text))
    return bool(CONTEXT_RE.search(text))


def build_title(text):
    label = get_label(text)
    if not label:
        return text.strip()
    codes = pickup_codes(text)
    if codes:
        detail = ', '.join(codes)
    elif CODE_NOTICE_RE.search(text):
        # Preserve codes outside the supported three-part format.
        return text.strip()
    elif DOOR_RE.search(text):
        detail = '家门口'
    else:
        instruction = INSTRUCTION_RE.search(text)
        method = instruction.group(1) if instruction else ''
        ways = [name for name in ('手机号', '运单号') if name in method]
        if ways:
            detail = '/'.join(ways) + '取件'
        elif '自提' in text:
            detail = '自提取货'
        elif '提货' in text:
            detail = '提货'
        elif '取货' in text:
            detail = '取货'
        else:
            detail = '取件'
    return f'{label}：{detail}'


def apple(*args):
    response = subprocess.run([*args, '--compact'], capture_output=True, text=True, timeout=25)
    try:
        payload = json.loads(response.stdout)
    except ValueError:
        raise RuntimeError(response.stderr.strip() or '未收到有效的系统回执，请核实结果') from None
    if not isinstance(payload, dict) or response.returncode or payload.get('ok') is not True:
        error = payload.get('error') if isinstance(payload, dict) else None
        if isinstance(error, dict):
            error = error.get('message')
        raise RuntimeError(error or response.stderr.strip() or '系统未确认操作成功')
    return payload.get('data')


def get_clipboard():
    data = apple('apple-clipboard', 'get')
    if isinstance(data, dict):
        data = data.get('text') or data.get('string')
    return data if isinstance(data, str) else ''


def create_reminder(title, list_name, notes):
    args = ['apple-reminders', 'create', '--title', title, '--list', list_name]
    if notes:
        args.extend(['--notes', notes])
    apple(*args)


def main():
    parser = argparse.ArgumentParser(description='一条快递短信生成一个新提醒，默认读取剪贴板')
    src = parser.add_mutually_exclusive_group()
    src.add_argument('--text', help='短信正文')
    src.add_argument('--text-file', help='UTF-8 文本文件')
    src.add_argument('--stdin', action='store_true', help='从标准输入读取')
    src.add_argument('--clipboard', action='store_true', help='从剪贴板读取')
    parser.add_argument('--list', default='快递')
    parser.add_argument('--notes', action='store_true', help='将短信原文存入备注')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--dry-run', action='store_true', help='仅预览，不创建提醒')
    args = parser.parse_args()

    def report(result, message):
        print(json.dumps(result, ensure_ascii=False) if args.json else message)

    try:
        if args.text is not None:
            raw = args.text
        elif args.text_file is not None:
            raw = Path(args.text_file).read_text(encoding='utf-8-sig')
        elif args.stdin:
            raw = sys.stdin.read()
        else:
            raw = get_clipboard()
        text = raw.strip()
        if not text:
            raise ValueError('没有收到短信正文')
        if not is_courier_message(text):
            report({'ok': False, 'skipped': True}, '已跳过')
            return 0
        title = build_title(text)
        if not args.dry_run:
            create_reminder(title, args.list, raw if args.notes else None)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        msg = '系统响应超时，请核实结果' if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        report({'ok': False, 'error': msg}, msg)
        return 1
    match = LOCATION_RE.search(text)
    report({'ok': True, 'created': not args.dry_run, 'title': title, 'list': args.list,
            'location': match.group() if match else None, 'codes': pickup_codes(text)},
           ('预览：' if args.dry_run else '已添加：') + title)
    return 0


if __name__ == '__main__':
    sys.exit(main())
