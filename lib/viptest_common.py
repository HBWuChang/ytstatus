"""VIPTest 插件共用的 OTP 解析与生成工具。"""
import base64
import hmac
import json
import os
import struct
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


class PluginError(Exception):
    pass


def pb_fields(data):
    def varint(pos):
        value = 0
        for shift in range(0, 70, 7):
            b = data[pos]
            pos += 1
            value |= (b & 127) << shift
            if b < 128:
                return value, pos
        raise ValueError('Invalid protobuf')
    pos = 0
    while pos < len(data):
        tag, pos = varint(pos)
        if tag & 7 == 0:
            value, pos = varint(pos)
        elif tag & 7 == 2:
            size, pos = varint(pos)
            value = data[pos:pos + size]
            if len(value) != size:
                raise ValueError('Truncated protobuf')
            pos += size
        else:
            raise ValueError('Unsupported protobuf field')
        yield tag >> 3, value


def otp_settings(value):
    if value.startswith('otpauth-migration://'):
        # Query '+' may be literal base64; do not turn it into a space.
        q = parse_qs(urlsplit(value).query.replace('+', '%2B'))
        raw = q['data'][0]
        fields = list(pb_fields(base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4))))
        entries = [dict(pb_fields(v)) for k, v in fields if k == 1]
        if len(entries) != 1:
            raise PluginError('TOTP 迁移链接必须仅包含一个账号')
        entry = entries[0]
        if entry.get(6) != 2 or entry.get(4) not in (1, 2, 3) or entry.get(5) not in (1, 2):
            raise PluginError('不支持的 OTP 类型、算法或位数')
        return entry[1], {1: 'sha1', 2: 'sha256', 3: 'sha512'}[entry[4]], {1: 6, 2: 8}[entry[5]], 30
    if value.startswith('otpauth://totp/'):
        q = parse_qs(urlsplit(value).query)
        secret = q['secret'][0]
        algorithm = q.get('algorithm', ['SHA1'])[0].lower()
        digits = int(q.get('digits', ['6'])[0])
        period = int(q.get('period', ['30'])[0])
    else:
        secret, algorithm, digits, period = value, 'sha1', 6, 30
    if algorithm not in ('sha1', 'sha256', 'sha512') or digits not in (6, 8) or period <= 0:
        raise PluginError('不支持的 TOTP 参数')
    secret = secret.replace(' ', '').upper()
    return base64.b32decode(secret + '=' * (-len(secret) % 8)), algorithm, digits, period


def totp(value, now=None):
    secret, algorithm, digits, period = otp_settings(value)
    digest = hmac.new(secret, struct.pack('>Q', int(time.time() if now is None else now) // period), algorithm).digest()
    offset = digest[-1] & 15
    number = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7fffffff
    return str(number % (10 ** digits)).zfill(digits)


def otp_gate(state, period=30):
    """Sleep until the next TOTP step if the previous code was submitted in this step."""
    try:
        last = float(json.loads(state.read_text()).get('at', 0))
    except (OSError, ValueError, TypeError, AttributeError):
        last = 0
    now = time.time()
    if last and int(now // period) == int(last // period):
        time.sleep(period - now % period + 1)


def otp_mark(state):
    tmp = Path(str(state) + '.tmp')
    tmp.write_text(json.dumps({'at': time.time()}))
    os.chmod(tmp, 0o600)
    tmp.replace(state)
