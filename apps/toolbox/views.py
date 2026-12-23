# apps/toolbox/views.py
"""工具盒接口：注册、token 续期、同步（state/pull/push）、备忘与分类 CRUD。

统一返回：{"code": 0, "msg": "success", "data": {...}}；失败 code != 0。
鉴权：Authorization: Bearer *** /token_login/ 同一套 token）。
"""

import json
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Case, IntegerField, Value, When
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import services
from .models import Category, Memo, SyncState


# ---------------------------------------------------------------------------
# 返回封装 / 参数解析
# ---------------------------------------------------------------------------

def _json_ok(data=None, msg='success'):
    body = {'code': 0, 'msg': msg}
    if data is not None:
        body['data'] = data
    return JsonResponse(body)


def _json_err(msg, code=1, http=200, data=None):
    body = {'code': code, 'msg': msg}
    if data is not None:
        body['data'] = data
    return JsonResponse(body, status=http)


def _body(request):
    """同时接受 JSON body 与表单（x-www-form-urlencoded / multipart）。"""
    if request.body:
        try:
            payload = json.loads(request.body.decode('utf-8'))
            if isinstance(payload, dict):
                return payload
        except (ValueError, UnicodeDecodeError):
            pass
    return request.POST.dict()


def _auth(request):
    user = services.user_from_request(request)
    if user is None:
        return None, _json_err('未登录或登录已过期', code=401, http=401)
    return user, None


def _parse_ymd(value):
    text = (value or '').strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        return None


def _memo_order(qs):
    return qs.annotate(
        _null=Case(When(remind_at__isnull=True, then=Value(1)), default=Value(0), output_field=IntegerField())
    ).order_by('_null', 'remind_at', '-created_at')


# ---------------------------------------------------------------------------
# 注册 / token 续期
# ---------------------------------------------------------------------------

@csrf_exempt
def register(request):
    if request.method != 'POST':
        return _json_err('仅支持 POST 请求', http=405)
    cleaned, err = services.validate_register(_body(request))
    if err:
        return _json_err(err)
    try:
        user = services.create_user(cleaned)
    except Exception:
        return _json_err('注册失败，请稍后再试')
    return _json_ok(
        {'uid': user.uid, 'account': user.account, 'name': user.name},
        msg='注册成功',
    )


@csrf_exempt
def token_refresh(request):
    if request.method != 'POST':
        return _json_err('仅支持 POST 请求', http=405)
    user, err = _auth(request)
    if err:
        return err
    return _json_ok(
        {'token': services.issue_token(user), 'expires_in': services.token_ttl_seconds()},
        msg='续期成功',
    )


# ---------------------------------------------------------------------------
# 同步：state / pull / push
# ---------------------------------------------------------------------------

@csrf_exempt
def sync_state(request):
    if request.method != 'GET':
        return _json_err('仅支持 GET 请求', http=405)
    user, err = _auth(request)
    if err:
        return err
    return _json_ok({
        'revision': services.get_revision(user),
        'memo_count': Memo.objects.filter(owner=user, is_deleted=False).count(),
    })


@csrf_exempt
def sync_pull(request):
    if request.method != 'GET':
        return _json_err('仅支持 GET 请求', http=405)
    user, err = _auth(request)
    if err:
        return err
    cats = list(Category.objects.filter(owner=user).order_by('sort_order', 'id'))
    memos = list(Memo.objects.filter(owner=user).select_related('category').order_by('id'))
    return _json_ok({
        'revision': services.get_revision(user),
        'categories': [services.category_to_json(c) for c in cats],
        'memos': [services.memo_to_json(m) for m in memos],
    })


@csrf_exempt
def sync_push(request):
    """本地覆盖云端：把客户端全量快照写入云端。

    必须带 base_revision（客户端上次同步成功时的 revision）。
    云端 revision 已经变了 → 409，客户端弹「本地覆盖云端 / 云端覆盖本地 / 稍后」。
    """
    if request.method != 'POST':
        return _json_err('仅支持 POST 请求', http=405)
    user, err = _auth(request)
    if err:
        return err
    data = _body(request)
    try:
        base_revision = int(data.get('base_revision'))
    except (TypeError, ValueError):
        return _json_err('缺少 base_revision')
    categories = data.get('categories') or []
    memos = data.get('memos') or []
    if not isinstance(categories, list) or not isinstance(memos, list):
        return _json_err('categories / memos 必须是数组')
    try:
        with transaction.atomic():
            state = SyncState.objects.select_for_update().filter(owner=user).first()
            if state is None:
                state = SyncState.objects.create(owner=user, revision=0)
            if base_revision != state.revision:
                return _json_err(
                    '云端版本已变化，请先选择同步方向',
                    code=409,
                    http=409,
                    data={'revision': state.revision},
                )
            for item in categories:
                if not isinstance(item, dict):
                    raise ValueError('categories 元素必须是对象')
                services.upsert_category(user, item)
            for item in memos:
                if not isinstance(item, dict):
                    raise ValueError('memos 元素必须是对象')
                services.upsert_memo(user, item)
            state.revision += 1
            state.updated_at = timezone.now()
            state.save(update_fields=['revision', 'updated_at'])
            new_revision = state.revision
    except ValueError as exc:
        return _json_err(str(exc))
    return _json_ok({'revision': new_revision}, msg='同步成功')


# ---------------------------------------------------------------------------
# 备忘 CRUD
# ---------------------------------------------------------------------------

@csrf_exempt
def memos(request):
    user, err = _auth(request)
    if err:
        return err

    if request.method == 'GET':
        qs = Memo.objects.filter(owner=user, is_deleted=False).select_related('category')
        start = _parse_ymd(request.GET.get('start'))
        end = _parse_ymd(request.GET.get('end'))
        if start:
            qs = qs.filter(remind_at__gte=datetime.combine(start, datetime.min.time()))
        if end:
            qs = qs.filter(remind_at__lt=datetime.combine(end + timedelta(days=1), datetime.min.time()))
        if request.GET.get('upcoming') in ('1', 'true'):
            qs = qs.filter(remind_at__isnull=False, remind_at__gte=timezone.now())
        qs = _memo_order(qs)
        return _json_ok({'memos': [services.memo_to_json(m) for m in qs]})

    if request.method == 'POST':
        try:
            with transaction.atomic():
                memo = services.upsert_memo(user, _body(request))
                revision = services.bump_revision(user)
        except ValueError as exc:
            return _json_err(str(exc))
        return _json_ok({'memo': services.memo_to_json(memo), 'revision': revision}, msg='已保存')

    return _json_err('仅支持 GET / POST 请求', http=405)


@csrf_exempt
def memo_detail(request, client_uuid):
    user, err = _auth(request)
    if err:
        return err
    memo = Memo.objects.filter(owner=user, client_uuid=client_uuid).select_related('category').first()
    if memo is None:
        return _json_err('备忘不存在', code=404, http=404)

    if request.method == 'GET':
        return _json_ok({'memo': services.memo_to_json(memo)})

    if request.method in ('PATCH', 'PUT', 'POST'):
        payload = _body(request)
        payload['client_uuid'] = client_uuid
        try:
            with transaction.atomic():
                memo = services.upsert_memo(user, payload)
                revision = services.bump_revision(user)
        except ValueError as exc:
            return _json_err(str(exc))
        return _json_ok({'memo': services.memo_to_json(memo), 'revision': revision}, msg='已保存')

    if request.method == 'DELETE':
        with transaction.atomic():
            memo.is_deleted = True
            memo.updated_at = timezone.now()
            memo.save(update_fields=['is_deleted', 'updated_at'])
            revision = services.bump_revision(user)
        return _json_ok({'client_uuid': client_uuid, 'revision': revision}, msg='已删除')

    return _json_err('不支持的请求方法', http=405)


@csrf_exempt
def memos_upcoming(request):
    if request.method != 'GET':
        return _json_err('仅支持 GET 请求', http=405)
    user, err = _auth(request)
    if err:
        return err
    try:
        limit = int(request.GET.get('limit') or 20)
    except ValueError:
        limit = 20
    limit = min(max(limit, 1), 100)
    qs = Memo.objects.filter(
        owner=user, is_deleted=False, remind_at__isnull=False, remind_at__gte=timezone.now()
    ).select_related('category').order_by('remind_at')[:limit]
    return _json_ok({'memos': [services.memo_to_json(m) for m in qs]})


@csrf_exempt
def memos_calendar(request):
    """按日统计条数：?year=2026&month=12（month 省略则统计整年）。"""
    if request.method != 'GET':
        return _json_err('仅支持 GET 请求', http=405)
    user, err = _auth(request)
    if err:
        return err
    try:
        year = int(request.GET.get('year') or timezone.now().year)
    except ValueError:
        return _json_err('year 必须是整数')
    month_raw = request.GET.get('month')
    month = None
    qs = Memo.objects.filter(owner=user, is_deleted=False, remind_at__isnull=False)
    if month_raw:
        try:
            month = int(month_raw)
        except ValueError:
            return _json_err('month 必须是整数')
        if not 1 <= month <= 12:
            return _json_err('month 取值范围 1-12')
        start = datetime(year, month, 1)
        end = datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
    else:
        start = datetime(year, 1, 1)
        end = datetime(year + 1, 1, 1)

    days = {}
    for remind_at in qs.filter(remind_at__gte=start, remind_at__lt=end).values_list('remind_at', flat=True):
        key = remind_at.strftime('%Y-%m-%d')
        days[key] = days.get(key, 0) + 1
    return _json_ok({'year': year, 'month': month, 'days': days})


# ---------------------------------------------------------------------------
# 分类 CRUD
# ---------------------------------------------------------------------------

@csrf_exempt
def categories(request):
    user, err = _auth(request)
    if err:
        return err

    if request.method == 'GET':
        qs = Category.objects.filter(owner=user, is_deleted=False).order_by('sort_order', 'id')
        return _json_ok({'categories': [services.category_to_json(c) for c in qs]})

    if request.method == 'POST':
        try:
            with transaction.atomic():
                cat = services.upsert_category(user, _body(request))
                revision = services.bump_revision(user)
        except ValueError as exc:
            return _json_err(str(exc))
        return _json_ok({'category': services.category_to_json(cat), 'revision': revision}, msg='已保存')

    return _json_err('仅支持 GET / POST 请求', http=405)


@csrf_exempt
def category_detail(request, client_uuid):
    user, err = _auth(request)
    if err:
        return err
    cat = Category.objects.filter(owner=user, client_uuid=client_uuid).first()
    if cat is None:
        return _json_err('分类不存在', code=404, http=404)

    if request.method == 'GET':
        return _json_ok({'category': services.category_to_json(cat)})

    if request.method in ('PATCH', 'PUT', 'POST'):
        payload = _body(request)
        payload['client_uuid'] = client_uuid
        try:
            with transaction.atomic():
                cat = services.upsert_category(user, payload)
                revision = services.bump_revision(user)
        except ValueError as exc:
            return _json_err(str(exc))
        return _json_ok({'category': services.category_to_json(cat), 'revision': revision}, msg='已保存')

    if request.method == 'DELETE':
        with transaction.atomic():
            cat.is_deleted = True
            cat.updated_at = timezone.now()
            cat.save(update_fields=['is_deleted', 'updated_at'])
            revision = services.bump_revision(user)
        return _json_ok({'client_uuid': client_uuid, 'revision': revision}, msg='已删除')

    return _json_err('不支持的请求方法', http=405)
