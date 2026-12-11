# apps/llm_chat/admin_views.py
"""LLM 对话的后台页面：出厂默认参数（ChatSetting 里 key = chat_factory_defaults）。

这组值只影响两件事：
  1) 新建会话的初始参数
  2) 已有会话里点「恢复默认设置」时写回去的值
不会改动任何已有会话的当前配置，也不用重启服务（每次读库）。
"""

import json
import logging

from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from apps.suadmin.decorators import require_perm
from apps.suadmin.permissions import (
    PERM_LLMCHAT_DEFAULTS_EDIT,
    PERM_LLMCHAT_DEFAULTS_VIEW,
)

from .models import ChatSetting
from .services import DEFAULT_PARAMS, FACTORY_DEFAULTS_KEY, get_factory_defaults

logger = logging.getLogger(__name__)

# 数值型参数：key -> (中文名, 下限, 上限, 是否整数, 说明)
NUM_FIELDS = {
    'temperature': ('Temperature', 0.0, 2.0, False, '0~2，越大越发散；网页端默认 1.0'),
    'top_p': ('Top P', 0.01, 1.0, False, '0.01~1，越小候选越窄'),
    'presence_penalty': ('Presence Penalty', 0.0, 2.0, False, '话题重复惩罚，0 表示不惩罚'),
    'frequency_penalty': ('Frequency Penalty', 0.0, 2.0, False, '高频词惩罚，0 表示不惩罚'),
    'max_tokens': ('Max Tokens', 1.0, 65536.0, True, '单次回复上限（token）'),
}

# 开关型参数：key -> 中文名
BOOL_FIELDS = {
    'web_search_enabled': '联网搜索（DeepSeek 原生）',
    'tavily_search_enabled': 'Tavily 搜索（函数工具）',
    'thinking_enabled': '深度思考',
    'safety_check_enabled': '安全校验',
    'tools_enabled': '高级功能（tools 调用）',
}

def _fmt_number(value):
    """把 1.0 显示成 1，0.7 显示成 0.7 —— 别在界面上出现 65536.0。"""
    value = float(value)
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return ('%.4f' % value).rstrip('0').rstrip('.')

def _render(request, values, errors=None):
    """把 dict 拍平成模板好用的行，模板里不用做取值逻辑。"""
    row = ChatSetting.objects.filter(pk=FACTORY_DEFAULTS_KEY).first()

    num_rows = []
    for key, spec in NUM_FIELDS.items():
        label, low, high, is_int, hint = spec
        num_rows.append({
            'key': key,
            'label': label,
            'hint': hint,
            'value': _fmt_number(values.get(key, DEFAULT_PARAMS[key])),
            'min': _fmt_number(low),
            'max': _fmt_number(high),
            'step': '1' if is_int else '0.05',
            'code_default': _fmt_number(DEFAULT_PARAMS[key]),
        })

    bool_rows = []
    for key, label in BOOL_FIELDS.items():
        bool_rows.append({
            'key': key,
            'label': label,
            'checked': bool(values.get(key, DEFAULT_PARAMS[key])),
            'code_default': '开' if DEFAULT_PARAMS[key] else '关',
        })

    return render(request, 'llm_chat/admin/defaults.html', {
        'num_rows': num_rows,
        'bool_rows': bool_rows,
        'row': row,
        'errors': errors or [],
    })

@require_perm(PERM_LLMCHAT_DEFAULTS_VIEW)
def defaults_index(request):
    """出厂默认参数页：显示当前生效值（数据库覆盖值优先，否则代码内置）。"""
    return _render(request, get_factory_defaults())

@require_perm(PERM_LLMCHAT_DEFAULTS_EDIT)
@require_http_methods(['POST'])
def defaults_save(request):
    """保存出厂默认参数。校验不过就带着已填值回显，不吞输入。"""
    values = {}
    errors = []

    for key, spec in NUM_FIELDS.items():
        label, low, high, is_int, _hint = spec
        raw = (request.POST.get(key) or '').strip()
        try:
            val = float(raw)
        except (TypeError, ValueError):
            errors.append('%s 请填数字，你填的是「%s」' % (label, raw))
            continue
        if val != val or val in (float('inf'), float('-inf')):
            errors.append('%s 不是合法数字' % label)
            continue
        if val < low or val > high:
            errors.append('%s 必须在 %s ~ %s 之间，你填的是 %s'
                          % (label, _fmt_number(low), _fmt_number(high), _fmt_number(val)))
            continue
        values[key] = int(round(val)) if is_int else round(val, 4)

    for key in BOOL_FIELDS:
        values[key] = (request.POST.get(key) or '') in ('on', '1', 'true', 'True')

    if errors:
        display = get_factory_defaults()
        display.update(values)
        return _render(request, display, errors)

    if values.get('web_search_enabled') and values.get('tavily_search_enabled'):
        values['tavily_search_enabled'] = False
        messages.warning(request, '原生联网与 Tavily 搜索不能同时开启，已自动关掉 Tavily。')

    # 只存 DEFAULT_PARAMS 里的 5 个数值 + 5 个开关，不多也不少
    payload = {key: values[key] for key in DEFAULT_PARAMS}

    uid = (request.session.get('info') or {}).get('uid') or ''
    ChatSetting.objects.update_or_create(
        pk=FACTORY_DEFAULTS_KEY,
        defaults={
            'value': json.dumps(payload, ensure_ascii=False),
            'remark': ('后台保存 uid=%s' % uid)[:255],
        },
    )
    logger.info('出厂默认参数已更新：%s（操作人 uid=%s）', payload, uid)
    messages.success(
        request,
        '已保存。之后新建会话的初始参数、以及会话里点「恢复默认设置」都会用这组值；'
        '已有会话的当前配置不受影响。',
    )
    return redirect('llmchat_defaults_index')

@require_perm(PERM_LLMCHAT_DEFAULTS_EDIT)
@require_http_methods(['POST'])
def defaults_reset(request):
    """删掉后台覆盖值，回到代码里的 DEFAULT_PARAMS。"""
    deleted, _detail = ChatSetting.objects.filter(pk=FACTORY_DEFAULTS_KEY).delete()
    if deleted:
        logger.info('出厂默认参数的后台覆盖值已删除，恢复代码内置默认')
        messages.success(request, '已删除后台覆盖值，出厂默认恢复为代码内置值。')
    else:
        messages.info(request, '本来就没人改过，当前用的就是代码内置值。')
    return redirect('llmchat_defaults_index')