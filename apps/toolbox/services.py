# apps/toolbox/services.py
"""工具盒：鉴权、注册、序列化与 upsert 逻辑（views 只做参数提取与返回）。"""

import re
import uuid
from datetime import datetime, timedelta

import bcrypt
import jwt
from django.conf import settings
from django.utils import timezone

from apps.login.models import UserInfo

from .models import Category, Memo, SyncState

# 与 apps/login/forms.py 的 RegisterForm 校验规则保持一致
ACCOUNT_REGEX = r'^[A-Za-z0-9]{4,20}$'
NAME_REGEX = r'^[A-Za-z0-9]{4,16}$'
PWD_REGEX = r'^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)[\w!@#$%^&*()_+\-={}|;:\'",.<>/?]{8,20}$'
EMAIL_REGEX = r'^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z]{2,}(\.[a-zA-Z]{2,})?$'
REMIND_FMT = '%Y-%m-%d %H:%M'


# ---------------------------------------------------------------------------
# 认证（JWT Bearer，payload 与 apps/login/services.JwtService 一致）
# ---------------------------------------------------------------------------

def _jwt_conf():
    conf = getattr(settings, 'JWT_CONFIG', None) or {}
    return conf.get('ALGORITHM', 'HS256'), conf.get('ACCESS_TOKEN_EXPIRE_MINUTES', 60 * 24 * 3)


def issue_token(user):
    algorithm, expire_minutes = _jwt_conf()
    now = datetime.utcnow()
    payload = {
        'uid': user.uid,
        'account': user.account,
        'name': user.name,
        'exp': now + timedelta(minutes=expire_minutes),
        'iat': now,
    }
    return jwt.encode(payload, settings.TOKEN_SECRET_KEY, algorithm=algorithm)


def token_ttl_seconds():
    return _jwt_conf()[1] * 60


def user_from_request(request):
    """从 Authorization: Bearer *** 取 UserInfo；无效/过期/已删除返回 None。"""
    header = request.META.get('HTTP_AUTHORIZATION', '') or ''
    if not header.startswith('Bearer '):
        return None
    token = header[7:].strip()
    if not token:
        return None
    algorithm, _ = _jwt_conf()
    try:
        payload = jwt.decode(token, settings.TOKEN_SECRET_KEY, algorithms=[algorithm])
    except Exception:
        return None
    uid = payload.get('uid')
    if not uid:
        return None
    return UserInfo.objects.filter(uid=uid, is_delete=False).first()


# ---------------------------------------------------------------------------
# 注册（独立实现，不依赖 login.forms，校验规则与网页注册相同）
# ---------------------------------------------------------------------------

def validate_register(data):
    """返回 (cleaned, error)。规则对齐 RegisterForm。"""
    account = str(data.get('account') or '').strip()
    name = str(data.get('name') or '').strip()
    email = str(data.get('email') or '').strip()
    phone = str(data.get('phone') or '').strip()
    pwd = str(data.get('pwd') or '')
    pwd_confirm = str(data.get('pwd_confirm') or '')

    if not re.match(ACCOUNT_REGEX, account):
        return None, '账户请填写为用英文与数字形式4-20位'
    if UserInfo.objects.filter(account=account).exists():
        return None, '该账户名已被注册'
    if not re.match(NAME_REGEX, name):
        return None, '昵称请填写为用英文与数字形式4-16位'
    if not re.match(EMAIL_REGEX, email):
        return None, '请填写正确的邮箱格式'
    if len(phone) > 11:
        return None, '手机号最多 11 位'
    if not re.match(PWD_REGEX, pwd):
        return None, '密码需8-20位且包含大小写字母和数字'
    if pwd != pwd_confirm:
        return None, '两次输入的密码不一致'
    return {'account': account, 'name': name, 'email': email, 'phone': phone, 'pwd': pwd}, None


def create_user(cleaned):
    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(cleaned['pwd'].encode('utf-8'), salt).decode('utf-8')
    return UserInfo.objects.create(
        account=cleaned['account'],
        name=cleaned['name'],
        email=cleaned['email'],
        phone=cleaned['phone'],
        password=hashed,
        salt=salt.decode('utf-8'),
    )


# ---------------------------------------------------------------------------
# 同步版本号
# ---------------------------------------------------------------------------

def get_revision(owner):
    state, _ = SyncState.objects.get_or_create(owner=owner)
    return state.revision


def bump_revision(owner):
    state, _ = SyncState.objects.get_or_create(owner=owner)
    SyncState.objects.filter(pk=state.pk).update(
        revision=state.revision + 1,
        updated_at=timezone.now(),
    )
    state.refresh_from_db()
    return state.revision


# ---------------------------------------------------------------------------
# 序列化 / 反序列化
# ---------------------------------------------------------------------------

def _ms(dt):
    return int(dt.timestamp() * 1000) if dt else None


def category_to_json(cat):
    return {
        'client_uuid': cat.client_uuid,
        'name': cat.name,
        'color_hex': cat.color_hex,
        'sort_order': cat.sort_order,
        'is_deleted': cat.is_deleted,
        'created_at_ms': _ms(cat.created_at),
        'updated_at_ms': _ms(cat.updated_at),
    }


def memo_to_json(memo):
    return {
        'client_uuid': memo.client_uuid,
        'title': memo.title,
        'content': memo.content,
        'remind_at': memo.remind_at.strftime(REMIND_FMT) if memo.remind_at else None,
        'all_day': memo.all_day,
        'is_done': memo.is_done,
        'category_uuid': memo.category.client_uuid if memo.category_id else None,
        'tags': list(memo.tags or []),
        'is_deleted': memo.is_deleted,
        'created_at_ms': _ms(memo.created_at),
        'updated_at_ms': _ms(memo.updated_at),
    }


def parse_remind_at(value):
    """接受 'YYYY-MM-DD HH:MM' / 'YYYY-MM-DD HH:MM:SS' / ISO 'T' / epoch 毫秒；空值返回 None。"""
    if value in (None, ''):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000.0)
    text = str(value).strip().replace('T', ' ')
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError('提醒时间格式应为 YYYY-MM-DD HH:MM')


def upsert_category(owner, data):
    client_uuid = str(data.get('client_uuid') or '').strip() or uuid.uuid4().hex
    name = str(data.get('name') or '').strip()
    if not name:
        raise ValueError('分类名不能为空')
    if len(name) > 32:
        raise ValueError('分类名最多 32 字')
    now = timezone.now()
    cat = Category.objects.filter(owner=owner, client_uuid=client_uuid).first()
    if cat is None:
        cat = Category(owner=owner, client_uuid=client_uuid, created_at=now, sort_order=0)
    cat.name = name
    if 'color_hex' in data:
        cat.color_hex = str(data.get('color_hex') or '#2b7de9')[:9]
    if 'sort_order' in data:
        try:
            cat.sort_order = int(data.get('sort_order') or 0)
        except (TypeError, ValueError):
            raise ValueError('sort_order 必须是整数')
    if 'is_deleted' in data:
        cat.is_deleted = bool(data.get('is_deleted'))
    cat.updated_at = now
    cat.save()
    return cat


def upsert_memo(owner, data):
    """按 client_uuid 新建或局部更新备忘。只更新请求里出现的字段（PATCH 语义）。"""
    client_uuid = str(data.get('client_uuid') or '').strip()
    memo = None
    if client_uuid:
        memo = Memo.objects.filter(owner=owner, client_uuid=client_uuid).first()
    is_new = memo is None
    if is_new:
        client_uuid = client_uuid or uuid.uuid4().hex
        title = str(data.get('title') or '').strip()
        if not title:
            raise ValueError('标题不能为空')
        memo = Memo(owner=owner, client_uuid=client_uuid, created_at=timezone.now())

    if is_new or 'title' in data:
        title = str(data.get('title') or '').strip()
        if not title:
            raise ValueError('标题不能为空')
        if len(title) > 200:
            raise ValueError('标题最多 200 字')
        memo.title = title

    if is_new or 'content' in data:
        memo.content = str(data.get('content') or '')

    if is_new or 'remind_at' in data:
        memo.remind_at = parse_remind_at(data.get('remind_at'))

    if is_new or 'all_day' in data:
        memo.all_day = bool(data.get('all_day'))

    if is_new or 'is_done' in data:
        memo.is_done = bool(data.get('is_done'))

    if is_new or 'tags' in data:
        tags = data.get('tags') or []
        if not isinstance(tags, list):
            raise ValueError('tags 必须是字符串数组')
        cleaned, seen = [], set()
        for raw in tags:
            name = str(raw).strip()
            if name and name.lower() not in seen:
                seen.add(name.lower())
                cleaned.append(name)
        memo.tags = cleaned

    if is_new or 'category_uuid' in data:
        category_uuid = str(data.get('category_uuid') or '').strip()
        memo.category = (
            Category.objects.filter(owner=owner, client_uuid=category_uuid).first()
            if category_uuid else None
        )

    if 'is_deleted' in data:
        memo.is_deleted = bool(data.get('is_deleted'))

    memo.updated_at = timezone.now()
    memo.save()
    return memo
