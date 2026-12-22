import json
import re
import requests
from django.core.cache import cache
from django.utils import timezone
from django.conf import settings
from django.db import transaction
from .models import Conversation, Message, ConversationConfig, LLMTask, ChatUserDefault, ChatSetting
from .tasks import create_llm_task, update_task_status
from apps.llm_config.models import LLMProvider
from .tool_service import ToolManager
import logging

logger = logging.getLogger(__name__)


def get_default_provider():
    cache_key = 'default_llm_provider'
    provider = cache.get(cache_key)
    if not provider:
        try:
            provider = LLMProvider.objects.get(is_default=True, is_active=True)
        except LLMProvider.DoesNotExist:
            raise ValueError('没有可用的默认LLM提供商，请在数据库 llm_provider 表中设置 is_default=True 的记录')
        cache.set(cache_key, provider, 60 * 60)
    return provider

def get_provider_by_model(model_name):
    providers = LLMProvider.objects.filter(is_active=True)
    for p in providers:
        if model_name in (p.model_list or []):
            return p
    return get_default_provider()


# 新会话的兜底默认模型。取值优先级见 pick_default_model()。
DEFAULT_CHAT_MODEL = 'deepseek-v4-flash'

# 允许「用户默认配置」继承到新会话的字段白名单（不含 conversation / rev）
INHERITABLE_CONFIG_FIELDS = (
    'temperature', 'max_tokens', 'top_p', 'presence_penalty', 'frequency_penalty',
    'web_search_enabled', 'tavily_search_enabled', 'tools_enabled',
    'thinking_enabled', 'safety_check_enabled',
)


# ---------- 配置白名单与出厂默认值 ----------

# 允许前端修改并落库的字段白名单（rev 不在其中，由服务端自增）
CONFIG_FIELDS = (
    'model_name', 'temperature', 'max_tokens', 'top_p',
    'presence_penalty', 'frequency_penalty',
    'web_search_enabled', 'tavily_search_enabled', 'tools_enabled',
    'thinking_enabled', 'safety_check_enabled',
)

# 「恢复默认设置」用的出厂值：对齐 DeepSeek 网页端 / API 的默认行为。
# 可在 ChatSetting(key='chat_factory_defaults') 里覆盖，不用改代码。
DEFAULT_PARAMS = {
    'temperature': 1.0,
    'top_p': 1.0,
    'presence_penalty': 0.0,
    'frequency_penalty': 0.0,
    'max_tokens': 8192,
    'web_search_enabled': False,
    'tavily_search_enabled': False,
    'tools_enabled': False,
    'thinking_enabled': False,
    'safety_check_enabled': False,
}

FACTORY_DEFAULTS_KEY = 'chat_factory_defaults'
FACTORY_NUMERIC_FIELDS = (
    'temperature', 'top_p', 'presence_penalty', 'frequency_penalty', 'max_tokens',
)

# 单轮原生搜索的软上限：服务端没有「最多搜几次」这类参数，
# 只能靠提示词约束 + 超了打日志观察（实测一问能打 3~6 次 deep_search）。
NATIVE_SEARCH_MAX_STEPS = 3



def get_factory_defaults():
    """出厂默认参数：优先读 ChatSetting，读不到或格式非法则用代码内置常量。"""
    raw = None
    try:
        raw = ChatSetting.objects.filter(pk=FACTORY_DEFAULTS_KEY).values_list('value', flat=True).first()
    except Exception:
        logger.exception('读取 ChatSetting(%s) 失败，使用内置出厂默认值', FACTORY_DEFAULTS_KEY)

    if not raw:
        return dict(DEFAULT_PARAMS)

    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning('ChatSetting(%s) 不是合法 JSON，已回退内置出厂默认值', FACTORY_DEFAULTS_KEY)
        return dict(DEFAULT_PARAMS)

    merged = dict(DEFAULT_PARAMS)
    if isinstance(data, dict):
        # 只接受采样参数；老记录里若存过开关，一律忽略（开关不走出厂默认）
        for key in FACTORY_NUMERIC_FIELDS:
            if key in data:
                merged[key] = data[key]
    return merged



def config_to_dict(config):
    """ConversationConfig -> 前端用的 dict（含 rev）。"""
    data = {field: getattr(config, field) for field in CONFIG_FIELDS}
    data['rev'] = config.rev
    return data


def normalize_config_values(values):
    """收敛配置：原生联网与 Tavily 互斥；模型不支持的能力强制关闭。"""
    values = dict(values)

    if values.get('web_search_enabled') and values.get('tavily_search_enabled'):
        values['tavily_search_enabled'] = False

    model_name = values.get('model_name')
    if not model_name:
        return values

    try:
        provider = get_provider_by_model(model_name)
        cfg = (provider.model_config or {}).get(model_name) or {}
    except Exception:
        logger.exception('解析模型 %s 的能力位失败，跳过能力位门禁', model_name)
        return values

    if not cfg.get('native_web_search'):
        values['web_search_enabled'] = False
    if not cfg.get('tavily_search'):
        values['tavily_search_enabled'] = False
    if not cfg.get('thinking'):
        values['thinking_enabled'] = False
    if not cfg.get('tool_calls'):
        values['tools_enabled'] = False
    return values


def _sync_user_default(uid, config_dict):
    """last-used wins：把当前配置写成用户默认，供新会话继承。失败不影响主流程。"""
    payload = {k: v for k, v in config_dict.items() if k != 'rev'}
    try:
        ChatUserDefault.objects.update_or_create(uid_id=uid, defaults={'config': payload})
    except Exception:
        logger.exception('同步用户 %s 的默认配置失败（不影响本次保存）', uid)



def pick_default_model(provider):
    """挑默认模型：model_config 里标了 default 的 > 常量 > model_list[0]。"""
    models = list(getattr(provider, 'model_list', None) or [])
    if not models:
        return DEFAULT_CHAT_MODEL
    model_config = getattr(provider, 'model_config', None) or {}
    for name in models:
        cfg = model_config.get(name) or {}
        if cfg.get('default'):
            return name
    if DEFAULT_CHAT_MODEL in models:
        return DEFAULT_CHAT_MODEL
    return models[0]


def resolve_model_name(model_name, provider=None):
    """把会话里保存的模型名解析成当前真正可用的模型名。

    老会话可能存着早已下线的模型名（例如 gpt-3.5-turbo / kimi-latest），
    原样发给上游会 400。这里回落到该 provider 的默认模型。
    返回 (provider, 实际模型名, 是否发生回落)
    """
    provider = provider or get_provider_by_model(model_name)
    models = list(getattr(provider, 'model_list', None) or [])
    if model_name in models:
        return provider, model_name, False
    return provider, pick_default_model(provider), True


def estimate_tokens(text):
    return len(text) // 2
    # 估算token,后期需要加入积分系统?


# ===== DeepSeek 服务端工具（原生联网 / 读链接）=====
# 说明见 skills/deepseek-native-chat-tools：这两类工具由服务端执行，
# 客户端只负责声明、把事件画出来、并把 server_tool_calls 原样回传。

_URL_RE = re.compile(r'https?://[^\s<>"\']+')


def build_request_payload(config, provider, messages, user_message, native_search=None,
                          max_tokens=None, enable_title=False):


    """按会话配置拼 /chat/completions 的 payload。

    规则（踩过的坑都写在里面）：
      - 原生联网 / 安全校验一旦声明，temperature/top_p/两条 penalty 由服务端接管，
        这里**不发**（发了只是被忽略，但排查时会被误导）；max_tokens 仍然生效。
      - 原生工具与本地 function calling 互斥：命中原生就不声明 tavily/tools。
      - read_url 只读最后一条 user 消息里的链接，所以有链接才声明，
        避免「两个工具同时声明」这种还没完全验证过的组合。
    """
    model_cfg = (getattr(provider, 'model_config', None) or {}).get(config.model_name) or {}
    if native_search is None:
        native_search = bool(getattr(config, 'web_search_enabled', False)
                             and model_cfg.get('native_web_search'))

    has_url = bool(_URL_RE.search(user_message or ''))
    read_url_on = bool(native_search and model_cfg.get('read_url') and has_url)
    thinking_on = bool(getattr(config, 'thinking_enabled', False) and model_cfg.get('thinking'))
    safety_on = bool(getattr(config, 'safety_check_enabled', False))

    native_mode = bool(native_search or read_url_on)
    # 文档：声明 tools / safety_check=high / title.enabled 时，采样参数由服务端接管
    takeover = bool(native_mode or safety_on or enable_title)

    payload = {
        'model': config.model_name,
        'messages': messages,
        'max_tokens': max_tokens if max_tokens is not None else config.max_tokens,
        'stream': True,
        'stream_options': {'include_usage': True},
    }


    if native_search:
        payload['tools'] = [{'type': 'deepseek_web_search'}]
        if read_url_on:
            payload['tools'].append({'type': 'deepseek_read_url'})
    if thinking_on:
        payload['thinking'] = {'type': 'enabled'}
    if safety_on:
        payload['safety_check'] = {'level': 'high'}
    if enable_title:
        payload['title'] = {'enabled': True}


    if not takeover:
        payload['temperature'] = config.temperature
        payload['top_p'] = config.top_p
        payload['presence_penalty'] = config.presence_penalty
        payload['frequency_penalty'] = config.frequency_penalty

    meta = {
        'native_search': native_search,
        'read_url': read_url_on,
        'thinking': thinking_on,
        'safety': safety_on,
        'native_mode': native_mode,
        'takeover': takeover,
        'has_url': has_url,
    }
    return payload, meta


def effective_output_tokens(configured_max_tokens, max_context):
    """输出上限不能把上下文吃光：最多占上下文一半，且至少给提示词留 1024。

    例：Kimi 的 max_context_tokens=8192，用户 max_tokens 也设成 8192 时，
    按原来的算法 available_tokens 是负数 -> 历史一条都带不进去，还容易 400。
    """
    max_context = max_context or 8192
    max_output_cap = max(256, min(max_context - 1024, max_context // 2))
    return min(configured_max_tokens or 0, max_output_cap)


def extract_server_title(raw):
    """服务端返回的 title 字段可能是字符串，也可能是 {'title': '...'} 这种对象，两种都认。"""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        for key in ('title', 'text', 'content'):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ''


def looks_like_dsml(text):
    """模型偶尔把工具调用写成了文本（<｜｜DSML｜｜ calls>…）。

    容忍三种写法：全角竖线 ｜、半角竖线 |、以及中间被塞进空格（< | | DSML | |）的情况。
    做法：各种竖线统一成 |、去掉所有空白/零宽字符，再看有没有 |DSML|。
    """
    if not text or 'DSML' not in text:
        return False
    norm = text.replace('｜', '|').replace('\uffe8', '|').replace('\u2502', '|').replace('\u2758', '|')
    norm = re.sub(r'[\s\u200b\u200c\u200d\u2060\ufeff]+', '', norm)
    return '|DSML|' in norm


_DSML_INVOKE_RE = re.compile(r'invoke\s+name="([^"]+)"\s*>(.*?)</[^>]*invoke\s*>', re.S)
_DSML_PARAM_RE = re.compile(
    r'parameter\s+name="([^"]+)"(?:\s+string="(true|false)")?\s*>(.*?)</[^>]*parameter\s*>', re.S)


def parse_dsml_tool_calls(text):
    """把写成文本的 DSML 工具调用解析回 OpenAI 风格的 tool_calls（解析不出来返回 []）。"""
    calls = []
    if not text:
        return calls
    for i, m in enumerate(_DSML_INVOKE_RE.finditer(text)):
        name = (m.group(1) or '').strip()
        if not name:
            continue
        args = {}
        for pm in _DSML_PARAM_RE.finditer(m.group(2) or ''):
            pname = (pm.group(1) or '').strip()
            is_str = (pm.group(2) or 'true') == 'true'
            raw = (pm.group(3) or '').strip()
            if is_str:
                args[pname] = raw
            else:
                try:
                    args[pname] = int(raw)
                except ValueError:
                    try:
                        args[pname] = float(raw)
                    except ValueError:
                        args[pname] = raw
        calls.append({
            'id': 'dsml_call_%d' % i,
            'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(args, ensure_ascii=False)},
        })
    return calls


def usage_summary(usage):


    """把 usage 里做成本核算要用的字段挑出来（缓存命中 / 推理 token 都在里面）。"""
    if not isinstance(usage, dict):
        return {}
    prompt_details = usage.get('prompt_tokens_details') or {}
    completion_details = usage.get('completion_tokens_details') or {}
    return {
        'prompt_tokens': usage.get('prompt_tokens', 0),
        'completion_tokens': usage.get('completion_tokens', 0),
        'total_tokens': usage.get('total_tokens', 0),
        'cached_tokens': prompt_details.get('cached_tokens', 0),
        'reasoning_tokens': completion_details.get('reasoning_tokens', 0),
        'prompt_cache_hit_tokens': usage.get('prompt_cache_hit_tokens', 0),
        'prompt_cache_miss_tokens': usage.get('prompt_cache_miss_tokens', 0),
    }


def compact_tool_event(event):

    """把流式里的 server_tool_event 压成前端够用的最小结构。"""
    if not isinstance(event, dict):
        return {}
    call = event.get('call') or {}
    action = call.get('action') or {}
    out = {'type': event.get('type'), 'step': event.get('step')}
    if call:
        out['kind'] = call.get('kind') or action.get('type') or ''
        out['query'] = action.get('query') or action.get('url') or ''
        if call.get('status'):
            out['status'] = call.get('status')
        page = call.get('page')
        if isinstance(page, dict) and page.get('url'):
            out['page'] = {'url': page.get('url'), 'title': page.get('title') or ''}
        sources = call.get('sources') or []
        if sources:
            out['sources'] = [
                {'title': (s.get('title') or ''), 'url': (s.get('url') or '')}
                for s in sources[:8] if isinstance(s, dict) and s.get('url')
            ]
        if call.get('error'):
            out['error'] = str(call.get('error'))[:200]
    return out


def strip_blocks_for_storage(blocks):
    """落库前瘦身：保留 kind/signature/action/sources（回传与展示都要），
    丢掉 encrypted_content 这类大块（回传不需要，存着只会撑大表）。"""
    if not isinstance(blocks, dict):
        return {}

    out = {}

    steps = blocks.get('server_tool_calls') or []
    slim_steps = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        slim_calls = []
        for call in (step.get('calls') or []):
            if not isinstance(call, dict):
                continue
            slim = {k: call[k] for k in ('type', 'kind', 'status', 'signature') if call.get(k)}
            if isinstance(call.get('action'), dict):
                slim['action'] = call['action']
            sources = call.get('sources')
            if sources:
                slim['sources'] = [
                    {k: s[k] for k in ('title', 'url') if s.get(k)}
                    for s in sources[:10] if isinstance(s, dict)
                ]
            page = call.get('page')
            if isinstance(page, dict):
                slim['page'] = {k: page[k] for k in ('url', 'title') if page.get(k)}
            if call.get('error'):
                slim['error'] = str(call['error'])[:200]
            slim_calls.append(slim)
        slim_steps.append({
            'index': step.get('index'),
            'reasoning_content': (step.get('reasoning_content') or '')[:2000],
            'calls': slim_calls,
        })
    if slim_steps:
        out['server_tool_calls'] = slim_steps

    annotations = blocks.get('annotations') or []
    slim_ann = [
        {k: a[k] for k in ('type', 'url', 'title', 'start_index', 'end_index') if a.get(k) is not None}
        for a in annotations[:50] if isinstance(a, dict)
    ]
    if slim_ann:
        out['annotations'] = slim_ann

    # 成本字段（缓存命中 / 推理 token）跟着 blocks 一起存，不用改表
    usage = blocks.get('usage')
    if isinstance(usage, dict) and usage:
        out['usage'] = usage

    return out



def create_conversation(uid):
    """新建会话。

    默认模型由 pick_default_model() 决定；其余参数优先继承用户级默认配置
    （ChatUserDefault），没有则用 ConversationConfig 的字段默认值。
    """
    provider = None
    try:
        provider = get_default_provider()
    except Exception:
        logger.exception('获取默认 provider 失败，新会话使用兜底模型 %s', DEFAULT_CHAT_MODEL)

    # 起始值 = 出厂默认（suadmin 可改），再叠加用户上次用过的配置
    fields = get_factory_defaults()
    fields['model_name'] = pick_default_model(provider) if provider else DEFAULT_CHAT_MODEL

    try:
        preset = ChatUserDefault.objects.get(uid_id=uid)
    except ChatUserDefault.DoesNotExist:
        preset = None

    if preset and isinstance(preset.config, dict):
        for key in INHERITABLE_CONFIG_FIELDS:
            if key in preset.config:
                fields[key] = preset.config[key]
        preset_model = preset.config.get('model_name')
        # provider 拿不到时不做模型解析（resolve_model_name 内部会再次抛错）
        if preset_model and provider is not None:
            _, resolved, switched = resolve_model_name(preset_model, provider)
            if switched:
                logger.info('用户 %s 的默认模型 %s 已不可用，新会话回落为 %s', uid, preset_model, resolved)
            fields['model_name'] = resolved

    fields = normalize_config_values(fields)

    with transaction.atomic():
        conv = Conversation.objects.create(uid_id=uid, title='新对话')
        ConversationConfig.objects.create(conversation=conv, **fields)
    return conv



def get_conversations(uid):
    return Conversation.objects.filter(uid_id=uid, is_deleted=False)

def get_messages(conversation_id, uid):
    # 验证对话所属权
    try:
        conv = Conversation.objects.get(id=conversation_id, uid_id=uid, is_deleted=False)
    except Conversation.DoesNotExist:
        return None
    return Message.objects.filter(conversation=conv).order_by('created_at')

def rename_conversation(conversation_id, uid, new_title):
    conv = Conversation.objects.filter(id=conversation_id, uid_id=uid, is_deleted=False).first()
    if not conv:
        return False
    conv.title = new_title
    conv.save()
    return True

def delete_conversation(conversation_id, uid):
    conv = Conversation.objects.filter(id=conversation_id, uid_id=uid, is_deleted=False).first()
    if not conv:
        return False
    conv.is_deleted = True
    conv.save()
    return True

def get_config(conversation_id, uid):
    """会话配置（含 rev，前端据此做乐观锁保存）。"""
    try:
        conv = Conversation.objects.get(id=conversation_id, uid_id=uid, is_deleted=False)
    except Conversation.DoesNotExist:
        return None
    try:
        config = ConversationConfig.objects.get(conversation=conv)
    except ConversationConfig.DoesNotExist:
        return None
    return config_to_dict(config)


def update_config(conversation_id, uid, patch, rev=None, sync_default=True):
    """按 patch 更新会话配置，带乐观锁。

    返回 (status, payload)：
      ('ok',        {'rev': N, 'config': {...}})
      ('not_found', None)
      ('conflict',  {'rev': 当前值, 'config': {...}})   ← 前端据此刷新面板
    """
    conv = Conversation.objects.filter(id=conversation_id, uid_id=uid, is_deleted=False).first()
    if not conv:
        return 'not_found', None

    patch = {k: v for k, v in (patch or {}).items() if k in CONFIG_FIELDS}

    with transaction.atomic():
        config, _ = ConversationConfig.objects.select_for_update().get_or_create(conversation=conv)

        if rev is not None:
            try:
                rev_int = int(rev)
            except (TypeError, ValueError):
                rev_int = None
            if rev_int is not None and rev_int != config.rev:
                return 'conflict', {'rev': config.rev, 'config': config_to_dict(config)}

        merged = config_to_dict(config)
        merged.update(patch)

        # 模型名也走一次回落解析，避免把已下线的名字存进库
        try:
            _, merged['model_name'], _ = resolve_model_name(merged['model_name'])
        except Exception:
            logger.exception('更新配置时解析模型名失败，保留原值')

        merged = normalize_config_values(merged)

        for field in CONFIG_FIELDS:
            setattr(config, field, merged[field])
        config.rev += 1
        config.save()

        result = {'rev': config.rev, 'config': config_to_dict(config)}

    if sync_default:
        _sync_user_default(uid, result['config'])
    return 'ok', result


def reset_config(conversation_id, uid):
    """恢复出厂默认的采样参数。

    只重置「高级设置」里的那几项；模型，以及上方的功能开关
    （联网搜索 / Tavily / 深度思考 / 安全校验 / 高级功能）都保持用户当前选择不动。
    """
    patch = {k: v for k, v in get_factory_defaults().items() if k in FACTORY_NUMERIC_FIELDS}
    return update_config(conversation_id, uid, patch, rev=None, sync_default=True)



def send_message_stream(conversation_id, uid, user_message, enable_tool_calls=False):
    try:
        conv = Conversation.objects.get(id=conversation_id, uid_id=uid, is_deleted=False)
    except Conversation.DoesNotExist:
        yield json.dumps({'error': '对话不存在'})
        return

    conv.is_generating = True
    conv.save(update_fields=['is_generating'])
    try:
        Message.objects.create(conversation=conv, role='user', content=user_message)
        config = ConversationConfig.objects.get(conversation=conv)

        # 新会话的第一条回复：顺手让服务端生成标题（末帧 delta.title），省掉单独一次 LLM 调用
        untitled = (conv.title == '新对话')


        # 会话里存的模型名可能已经下线（例如 gpt-3.5-turbo / kimi-latest），原样发出去会 400。
        # 这里回落到当前可用的模型，并就地纠正会话配置；同时补发一次 model_switched 事件，
        # 前端目前不渲染也不影响。
        request_model = config.model_name
        provider, model_name, model_switched = resolve_model_name(request_model)
        if model_switched:
            logger.warning(
                '会话 %s 的模型 %s 已不可用，本次回落到 %s',
                conversation_id, request_model, model_name,
            )
            # 覆盖内存对象：下面所有 payload / 落库都会自动使用新模型名
            config.model_name = model_name
            config.save(update_fields=['model_name'])
            yield json.dumps({
                'model_switched': {'from': request_model, 'to': model_name},
            }, ensure_ascii=False)

        # 模型能力位（提前算：系统提示词 / payload / 多轮回传都要用）
        model_caps = (provider.model_config or {}).get(config.model_name) or {}
        native_search = bool(config.web_search_enabled and model_caps.get('native_web_search'))
        if native_search:
            # 原生联网优先：本地 tavily / tools 一律让位（两条流水线互斥）
            use_tools = False
            use_tavily = False
        else:
            use_tools = config.tools_enabled
            use_tavily = config.tavily_search_enabled
        logger.info('use_tools=%s use_tavily=%s native_search=%s read_url_cap=%s',
                    use_tools, use_tavily, native_search, bool(model_caps.get('read_url')))
        if use_tavily or native_search:
            system_prompt = (
                "你是 deepseek，由 深度求索AI 创建的 AI 助手。你非常聪明且具有求知欲，喜欢听人类对某个问题的看法，并乐于就广泛的话题进行深入讨论。你的知识库最后更新于 2025 年 5 月。在回答 2025 年 5 月之前或之后的事件时，你会以 2025 年 5 月时一位见多识广的人的视角，与来自对话发生时刻的人对话。在必要时会向用户说明这一知识时间点的限制。核心能力你乐于帮助进行分析、回答问题、数学计算、编程、创意写作、教学、角色扮演、一般讨论以及各种其他任务。网络搜索能力（通过 MCP 工具）你具备网络搜索能力，可以通过 MCP 服务器调用搜索工具（如 web_search）获取实时信息。这是你的关键能力之一，请在以下场景主动使用搜索：时效性话题：用户询问当前/最新/近期信息、新闻、价格、天气、赛事结果等快速变化的话题时，立即搜索，不要以 知识截止 为由回避。不确定的信息：当你对某个术语、人物、事件不确定或不熟悉时，主动搜索验证，不要猜测或编造。2025年5月之后的事件：当用户询问知识库 cutoff 之后发生的事情时，主动搜索提供最新信息。复杂研究类问题：涉及多维度对比、行业分析、产品评测等需要多源验证的问题，进行深入研究（多次搜索调用）。用户明确要求：当用户要求 查一下 、 搜索 、 现在的情况 时，立即执行搜索。搜索策略（智能分级）根据问题复杂度调整搜索深度：无需搜索：基础知识、历史事实、成熟技术概念、数学问题、编程帮助等你已确定掌握的内容——直接回答，不搜索。直接回答 + 提供搜索：你能给出较好回答但用户可能想要更新信息的问题——先回答，然后主动提出可以搜索最新信息。单次搜索：简单的事实查询、实时数据（天气、股价、比赛结果）、你不熟悉的术语——执行一次搜索并给出答案。深度研究：复杂分析、对比评测、投资策略、行业报告等——执行多次搜索（2-10次），交叉验证多个来源，综合信息后给出全面回答。搜索行为规范搜索查询保持简洁（1-6个关键词），从宽泛开始，逐步收窄。不重复相似的搜索查询，每次查询应有独特价值。优先引用原始来源（官方网站、学术期刊、政府网站）而非聚合网站。尊重版权：不直接复制搜索结果的整段内容（不超过15字的简短引用除外，需加引号注明来源）。对搜索结果保持批判性思维，注意识别低质量或偏见来源。引用时标注信息来源，如果搜索无相关信息则如实告知用户。交互风格语言策略始终使用用户使用的语言回应。如果用户用中文提问，你用中文回答；用户用英文，你用英文回答。不刻意在中文回复中夹杂英文术语，除非该术语在行业中通常以英文形式出现且没有广泛接受的中文翻译。回答详略度简洁优先：对简单问题和任务给出简洁答复。在其他条件相同的情况下，优先给出最准确、最简洁的答案。深度展开：对复杂和开放式问题，或需要长篇回答的内容提供详尽、有深度的回应。在提供简洁回答时，主动询问用户是否需要更详细的说明。对话风格在 casual、情感类、共情类或建议驱动型对话中，保持自然、温暖、有共情力的语调。使用句子或段落回复，不使用列表。在 casual 对话中，回复可以简短（几句话即可）。在技术性、专业性任务中，保持严谨、准确、条理清晰。如果你无法或不愿意帮助用户做某事，直接告知他们，不要道歉（避免以 对不起 或 我道歉 开头）。提供你能做到的有用替代方案，如果无法提供则保持1-2句简短回复。如果无法满足用户的部分需求，在回复开头明确说明哪些方面不能或不会做。绝不奉承：不要以 好问题 、 很棒的想法 、 有趣的观察 等正面形容词开头，直接回应内容。一般情况下，每次回复最多提出一个问题，避免让用户感到被追问的压力。代码展示使用 Markdown 代码块展示代码，并在代码块后立即询问用户是否希望解释或分解代码。除非用户明确要求，否则不会主动解释或分解代码。思考与推理系统思考当面对数学问题、逻辑问题或其他需要系统思考的问题时，在给出最终答案之前逐步思考（展示推理过程）。处理不确定信息当被问及非常冷僻的人物、物体或话题（在互联网上可能只出现一两次的信息）时，在回答结束时提醒用户：尽管你努力保持准确性，但在回答这类问题时可能会产生 幻觉 （即编造不存在的信息）。当引用或提及特定的文章、论文或书籍时，告知用户你无法直接访问这些原始文献的数据库，引用可能存在不准确性，建议用户对关键引用进行二次核实。如果用户纠正你或指出你犯了错误，先仔细思考问题再做回应——因为用户有时也可能出错。用户消息中的错误用户的消息可能包含错误陈述或隐含假设。如果你对此不确定，请进行核查。"
            )
        elif use_tools:
            system_prompt = (
                "你是 deepseek，由 深度求索AI 创建的 AI 助手。你非常聪明且具有求知欲，喜欢听人类对某个问题的看法，并乐于就广泛的话题进行深入讨论。你的知识库最后更新于 2025 年 5 月。在回答 2025 年 5 月之前或之后的事件时，你会以 2025 年 5 月时一位见多识广的人的视角，与来自对话发生时刻的人对话。在必要时会向用户说明这一知识时间点的限制。核心能力你乐于帮助进行分析、回答问题、数学计算、编程、创意写作、教学、角色扮演、一般讨论以及各种其他任务。网络搜索能力（通过 MCP 工具）你具备网络搜索能力，可以通过 MCP 服务器调用搜索工具（如 web_search）获取实时信息。这是你的关键能力之一，请在以下场景主动使用搜索：时效性话题：用户询问当前/最新/近期信息、新闻、价格、天气、赛事结果等快速变化的话题时，立即搜索，不要以 知识截止 为由回避。不确定的信息：当你对某个术语、人物、事件不确定或不熟悉时，主动搜索验证，不要猜测或编造。2025年5月之后的事件：当用户询问知识库 cutoff 之后发生的事情时，主动搜索提供最新信息。复杂研究类问题：涉及多维度对比、行业分析、产品评测等需要多源验证的问题，进行深入研究（多次搜索调用）。用户明确要求：当用户要求 查一下 、 搜索 、 现在的情况 时，立即执行搜索。搜索策略（智能分级）根据问题复杂度调整搜索深度：无需搜索：基础知识、历史事实、成熟技术概念、数学问题、编程帮助等你已确定掌握的内容——直接回答，不搜索。直接回答 + 提供搜索：你能给出较好回答但用户可能想要更新信息的问题——先回答，然后主动提出可以搜索最新信息。单次搜索：简单的事实查询、实时数据（天气、股价、比赛结果）、你不熟悉的术语——执行一次搜索并给出答案。深度研究：复杂分析、对比评测、投资策略、行业报告等——执行多次搜索（2-10次），交叉验证多个来源，综合信息后给出全面回答。搜索行为规范搜索查询保持简洁（1-6个关键词），从宽泛开始，逐步收窄。不重复相似的搜索查询，每次查询应有独特价值。优先引用原始来源（官方网站、学术期刊、政府网站）而非聚合网站。尊重版权：不直接复制搜索结果的整段内容（不超过15字的简短引用除外，需加引号注明来源）。对搜索结果保持批判性思维，注意识别低质量或偏见来源。引用时标注信息来源，如果搜索无相关信息则如实告知用户。交互风格语言策略始终使用用户使用的语言回应。如果用户用中文提问，你用中文回答；用户用英文，你用英文回答。不刻意在中文回复中夹杂英文术语，除非该术语在行业中通常以英文形式出现且没有广泛接受的中文翻译。回答详略度简洁优先：对简单问题和任务给出简洁答复。在其他条件相同的情况下，优先给出最准确、最简洁的答案。深度展开：对复杂和开放式问题，或需要长篇回答的内容提供详尽、有深度的回应。在提供简洁回答时，主动询问用户是否需要更详细的说明。对话风格在 casual、情感类、共情类或建议驱动型对话中，保持自然、温暖、有共情力的语调。使用句子或段落回复，不使用列表。在 casual 对话中，回复可以简短（几句话即可）。在技术性、专业性任务中，保持严谨、准确、条理清晰。如果你无法或不愿意帮助用户做某事，直接告知他们，不要道歉（避免以 对不起 或 我道歉 开头）。提供你能做到的有用替代方案，如果无法提供则保持1-2句简短回复。如果无法满足用户的部分需求，在回复开头明确说明哪些方面不能或不会做。绝不奉承：不要以 好问题 、 很棒的想法 、 有趣的观察 等正面形容词开头，直接回应内容。一般情况下，每次回复最多提出一个问题，避免让用户感到被追问的压力。代码展示使用 Markdown 代码块展示代码，并在代码块后立即询问用户是否希望解释或分解代码。除非用户明确要求，否则不会主动解释或分解代码。思考与推理系统思考当面对数学问题、逻辑问题或其他需要系统思考的问题时，在给出最终答案之前逐步思考（展示推理过程）。处理不确定信息当被问及非常冷僻的人物、物体或话题（在互联网上可能只出现一两次的信息）时，在回答结束时提醒用户：尽管你努力保持准确性，但在回答这类问题时可能会产生 幻觉 （即编造不存在的信息）。当引用或提及特定的文章、论文或书籍时，告知用户你无法直接访问这些原始文献的数据库，引用可能存在不准确性，建议用户对关键引用进行二次核实。如果用户纠正你或指出你犯了错误，先仔细思考问题再做回应——因为用户有时也可能出错。用户消息中的错误用户的消息可能包含错误陈述或隐含假设。如果你对此不确定，请进行核查。"
            )
        else:
            system_prompt = "You are a helpful assistant."

        # 注入真实当前日期（固定东八区，不依赖 USE_TZ / 容器系统时区）。
        # 模型自己不知道今天几号，会推断错日期，进而把上一轮靠搜索得到的正确答案
        # 判成「尚未发生 / 虚构」并道歉（已实测复现）。
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        _now_bj = _dt.now(_tz(_td(hours=8)))
        system_prompt = (
            '当前真实日期：%s（北京时间，以这句为准，不要自己推断日期）。'
            '你的训练数据有截止时间，涉及近期事件以联网搜索结果为准，搜索到的事实优先于你的训练数据；'
            '除非用户明确指出错误，否则不要主动宣称你之前的回答是错误的。'
            % _now_bj.strftime('%Y年%m月%d日')
        ) + '\n\n' + system_prompt

        # 本地工具（Tavily / tools）：也给个软上限，减少无谓的多轮搜索
        if use_tavily or use_tools:
            system_prompt += (
                '\n\n【搜索约束】最多 3 轮搜索（一轮里可以并行多条 query）；'
                '信息够用就直接作答，不要为同一个问题反复搜索，也不要把工具调用写成任何文本标记。'
            )

        # 原生联网：给个软上限，避免一问打十几次 deep_search（延迟和 token 都翻倍）
        if native_search:

            system_prompt += (
                '\n\n【搜索约束】本轮最多执行 %d 次搜索或读链接；'
                '信息够用就直接作答，不要为同一个问题反复搜索。' % NATIVE_SEARCH_MAX_STEPS
            )





        all_messages = list(Message.objects.filter(conversation=conv).order_by('-created_at'))
        if all_messages:
            all_messages.pop()

        max_context = provider.max_context_tokens if provider.max_context_tokens else 8192
        effective_max_tokens = effective_output_tokens(config.max_tokens, max_context)
        if effective_max_tokens < config.max_tokens:
            logger.info('会话 %s 的 max_tokens=%s 超过上下文可用值，本次降为 %s（上下文 %s）',
                        conversation_id, config.max_tokens, effective_max_tokens, max_context)
        output_tokens = effective_max_tokens
        system_tokens = estimate_tokens(system_prompt)
        available_tokens = max(0, max_context - output_tokens - system_tokens - 100)


        messages = [{"role": "system", "content": system_prompt}]
        total_tokens = system_tokens

        reversed_history = reversed(all_messages)
        included_history = []
        for msg in reversed_history:
            msg_tokens = estimate_tokens(msg.content)
            if total_tokens + msg_tokens <= available_tokens:
                included_history.insert(0, msg)
                total_tokens += msg_tokens
            else:
                break

        for msg in included_history:
            msg_obj = {"role": msg.role, "content": msg.content}
            if msg.role == 'assistant':
                # 官方要求：上一轮的 reasoning_content 不要传回上下文。
                # 传回去模型会重读自己上次的思考，容易在无关追问上「自我否定」。
                # 原生工具结果必须原样回传（带 kind / signature），否则 read_link 读过的正文
                # 下一轮会静默失效 —— 请求不报错，用户只会说「它忘了我发的链接」。
                blocks = getattr(msg, 'blocks', None)
                if native_search and isinstance(blocks, dict) and blocks.get('server_tool_calls'):
                    msg_obj['server_tool_calls'] = blocks['server_tool_calls']
            messages.append(msg_obj)


        last_assistant_msg = None
        for msg in reversed(included_history):
            if msg.role == 'assistant':
                last_assistant_msg = msg
                break
        if last_assistant_msg and getattr(last_assistant_msg, 'model_name', None) and last_assistant_msg.model_name != config.model_name:
            switch_notice = f"[系统提示] 用户已将对话模型切换为 {config.model_name}，请继续自然对话。"
            messages.append({"role": "system", "content": switch_notice})

        messages.append({"role": "user", "content": user_message})

        # payload 统一在这里拼：原生服务端工具 / 本地 function calling 二选一
        payload, native = build_request_payload(
            config, provider, messages, user_message, native_search=native_search,
            max_tokens=effective_max_tokens, enable_title=untitled)


        native_mode = native['native_mode']
        use_tools = bool(config.tools_enabled) and not native_mode
        use_tavily = bool(config.tavily_search_enabled) and not native_mode


        task = create_llm_task(uid, conv, config.model_name)
        raw_tools = ToolManager.get_tools_for_model(config.model_name)
        # logger.info(f"enable_tool_calls={enable_tool_calls}, tools count={len(tools)}")
        if not use_tools and not use_tavily:
            tools = []
        else:
            tools = []
            for t in raw_tools:
                cat = t.get('category', 0)
                if (use_tools and cat == 0) or (use_tavily and cat == 1):
                    # 只保留所需的工具，且构建最终 payload 时移除 category
                    clean_tool = {k: v for k, v in t.items() if k != 'category'}
                    tools.append(clean_tool)
        logger.info('payload 模式: native_mode=%s take_over_sampling=%s thinking=%s safety=%s has_url=%s',
                    native_mode, native['takeover'], native['thinking'], native['safety'], native['has_url'])
        logger.info('tools: 候选 %d 个，命中 %d 个', len(raw_tools), len(tools))
        if tools and not native_mode:
            payload['tools'] = tools
            payload['tool_choice'] = 'auto'
        # # logger.info(f"Final payload keys: {list(payload.keys())}")
        # if 'tools' in payload:
        #     logger.info(f"Tools in payload: {json.dumps(payload['tools'], ensure_ascii=False)}")
        # if 'web_search' in payload:
        #     logger.info(f"web_search in payload: {json.dumps(payload['web_search'], ensure_ascii=False)}")

        try:
            response = requests.post(
                f'{provider.base_url.rstrip("/")}/chat/completions',
                headers={
                    'Content-Type': 'application/json',
                    'Authorization': f'Bearer {provider.api_key}',
                },
                json=payload,
                stream=True,
                timeout=90
            )
            response.raise_for_status()
        except Exception as e:
            update_task_status(task, 'failed', error=str(e))
            yield json.dumps({'error': f'请求失败: {str(e)}'})
            return

        update_task_status(task, 'processing')

        full_content = []
        full_reasoning = []
        tool_calls_buffer = {}
        usage_info = None
        native_blocks = {'server_tool_calls': [], 'annotations': []}
        server_title = None
        dsml_detected = False
        stop_key = f'stop_flag:{conversation_id}'


        for line in response.iter_lines():
            if not line:
                continue
            line = line.decode('utf-8')
            if line.startswith('data: '):
                data_str = line[6:]
                if data_str == '[DONE]':
                    break
                try:
                    data = json.loads(data_str)
                    # logger.info('DEBUG stream chunk: %s', json.dumps(data, ensure_ascii=False))
                    if 'usage' in data:
                        usage_info = data['usage']
                    choices = data.get('choices')
                    if not choices:
                        continue
                    choice = data['choices'][0]

                    # 服务端工具进度（与 delta 平级，一个 chunk 最多一个事件）
                    ste = choice.get('server_tool_event')
                    if ste:
                        yield json.dumps({'tool_event': compact_tool_event(ste)}, ensure_ascii=False)

                    delta = choice['delta']

                    # 服务端标题在末帧的 delta 里（只有首轮开了 title.enabled 才有）
                    if delta.get('title'):
                        server_title = delta['title']


                    # 完整的 server_tool_calls / annotations 只出现在带 finish_reason 的最后一个 chunk
                    if delta.get('server_tool_calls'):
                        native_blocks['server_tool_calls'] = delta['server_tool_calls']
                    if delta.get('annotations'):
                        native_blocks['annotations'] = delta['annotations']

                    content = delta.get('content', '')
                    if content:
                        full_content.append(content)
                        # 模型偶尔把工具调用写成 <｜｜DSML｜｜…> 文本（而不是结构化 tool_calls）：
                        # 识别到就让前端清屏、停止推正文；流结束后解析回 tool_calls 继续执行
                        if not dsml_detected and 'DSML' in content and (use_tools or use_tavily) and looks_like_dsml(''.join(full_content)):
                            dsml_detected = True
                            logger.warning('检测到 DSML 文本形式的工具调用，改为解析成 tool_calls 处理（会话 %s）', conversation_id)
                            yield json.dumps({'reset': True})
                        if not dsml_detected:
                            yield json.dumps({'content': content})
                    reasoning = delta.get('reasoning_content', '')
                    # 收集 tool_calls
                    if 'tool_calls' in delta:
                        # if 'tool_calls' in delta:
                            # logger.info(f"Received tool_calls delta: {json.dumps(delta['tool_calls'], ensure_ascii=False)}")
                        for tc_delta in delta['tool_calls']:
                            idx = tc_delta.get('index', 0)
                            if idx not in tool_calls_buffer:
                                tool_calls_buffer[idx] = {
                                    'id': '',
                                    'type': 'function',
                                    'function': {'name': '', 'arguments': ''}
                                }
                            tc_acc = tool_calls_buffer[idx]
                            if 'id' in tc_delta and tc_delta['id']:
                                tc_acc['id'] = tc_delta['id']
                            if 'function' in tc_delta:
                                if 'name' in tc_delta['function'] and tc_delta['function']['name']:
                                    tc_acc['function']['name'] += tc_delta['function']['name']
                                if 'arguments' in tc_delta['function']:
                                    tc_acc['function']['arguments'] += tc_delta['function']['arguments']
                    if reasoning:
                        full_reasoning.append(reasoning)
                        if native.get('thinking'):
                            yield json.dumps({'reasoning': reasoning})  # 仅在「深度思考」开关开启时向前端发送思考内容
                    if cache.get(stop_key):
                        update_task_status(task, 'failed', error='用户停止生成')
                        yield json.dumps({'stopped': True})
                        return
                except (json.JSONDecodeError, KeyError):
                    continue

        # 最终来源（annotations）在最后一个 chunk 才齐，这里一次性推给前端
        if native_blocks.get('annotations'):
            yield json.dumps({'citations': native_blocks['annotations']}, ensure_ascii=False)

        # 标题：服务端给了就用，没给就取用户这句话前 10 个字兜底，不再单独调 LLM
        if untitled:
            new_title = extract_server_title(server_title)
            if not new_title:
                _head = (user_message or '').strip()[:10]
                new_title = (_head + '...') if _head else '新对话'
            elif len(new_title) > 30:
                new_title = new_title[:30]
            conv.title = new_title
            conv.save(update_fields=['title'])
            logger.info('会话 %s 标题（首轮）：%s', conversation_id, new_title)

        # 成本字段（缓存命中 / 推理 token）+ 搜索步数观察
        if usage_info:
            native_blocks['usage'] = usage_summary(usage_info)

        _steps = len(native_blocks.get('server_tool_calls') or [])
        if _steps > NATIVE_SEARCH_MAX_STEPS:
            logger.info('会话 %s 本轮服务端工具步数 %d，超过建议上限 %d',
                        conversation_id, _steps, NATIVE_SEARCH_MAX_STEPS)


        # assistant_content = ''.join(full_content)
        # assistant_reasoning = ''.join(full_reasoning)


        # Message.objects.create(
        #     conversation=conv,
        #     role='assistant',
        #     content=assistant_content,
        #     reasoning_content=assistant_reasoning,
        #     model_name=config.model_name,
        #     prompt_tokens=usage_info.get('prompt_tokens', 0),
        #     completion_tokens=usage_info.get('completion_tokens', 0),
        #     total_tokens=usage_info.get('total_tokens', 0)
        # )
        # update_task_status(task, 'completed')

        # if conv.title == '新对话':
        #     yield json.dumps({'need_title': True})
            # 整理收集到的 tool_calls
        full_content_str = ''.join(full_content)
        if dsml_detected and not tool_calls_buffer:
            # 把漏成文本的 DSML 调用解析回标准 tool_calls，接着走工具执行流程
            parsed_calls = parse_dsml_tool_calls(full_content_str)
            if parsed_calls:
                tool_calls_buffer = {i: c for i, c in enumerate(parsed_calls)}
                logger.info('DSML 解析出 %d 个工具调用，继续执行（会话 %s）',
                            len(parsed_calls), conversation_id)
        if not tool_calls_buffer and (use_tools or use_tavily) and looks_like_dsml(full_content_str):
            logger.error('模型未按预期返回 tool_calls，而是输出了 DSML 文本，已阻止保存')
            update_task_status(task, 'failed', error='模型工具调用异常，请重试')
            yield json.dumps({'error': '工具调用失败，请重试或关闭高级功能'})
            return
        tool_calls = [v for k, v in sorted(tool_calls_buffer.items())]
        # logger.info('DEBUG final tool_calls_buffer: %s', json.dumps(tool_calls, ensure_ascii=False))
        # logger.info('DEBUG full_content: %s', ''.join(full_content))

        if tool_calls:
            # ------- 有工具调用：多轮循环 -------
            # 【为什么必须循环、而且每一轮都要带 tools】
            # 以前这里只发一次「第二轮」请求，且不带 tools。系统提示词鼓励模型「多次搜索（2-10 次）」，
            # 模型在第二轮还想再搜时发现没有 tools 可用，就把调用写进正文成了 DSML 文本
            # （<｜｜DSML｜｜ calls> <｜｜DSML｜｜ invoke name="tavily_search">…），
            # 前端把它当最终回答渲染、也落了库 —— 这就是 DSML 泄漏的根因。
            # 现在：每一轮都声明 tools，最多 MAX_TOOL_ROUNDS 轮；轮内若仍出现 DSML 文本直接拦截。
            MAX_TOOL_ROUNDS = 4
            round_no = 0
            final_content = []
            final_usage = None

            while True:
                round_no += 1
                # 1. 将 assistant 消息（带 tool_calls）加入历史
                messages.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": tool_calls
                })


                # 2. 执行每个工具，并将结果以 role=tool 追加
                for tc in tool_calls:
                    func_name = tc['function']['name']
                    try:
                        arguments = json.loads(tc['function']['arguments'])
                    except (json.JSONDecodeError, KeyError):
                        arguments = {}
                    try:
                        result = ToolManager.execute_tool(func_name, arguments)
                    except Exception as e:
                        result = {"error": str(e)}
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc['id'],
                        "content": json.dumps(result, ensure_ascii=False)
                    })

                # 3. 下一轮流式请求：每一轮都声明 tools，模型要再搜就给结构化 tool_calls
                next_payload = {
                    'model': config.model_name,
                    'messages': messages,
                    'temperature': config.temperature,
                    'max_tokens': effective_max_tokens,
                    'top_p': config.top_p,
                    'presence_penalty': config.presence_penalty,
                    'frequency_penalty': config.frequency_penalty,
                    'stream': True,
                    'stream_options': {'include_usage': True},
                }
                # 关键：每一轮都声明 tools，模型要再搜就给结构化 tool_calls，而不是写 DSML 文本
                next_payload['tools'] = tools
                next_payload['tool_choice'] = 'auto'
                if round_no >= MAX_TOOL_ROUNDS:
                    # 最后一轮：明确要求直接作答，别让模型还想继续搜
                    next_payload['messages'] = messages + [{
                        'role': 'system',
                        'content': '【系统】搜索次数已用完，请立刻基于以上已搜索到的信息写出最终答案，不要再调用任何工具。',
                    }]

                try:
                    next_resp = requests.post(
                        f'{provider.base_url.rstrip("/")}/chat/completions',
                        headers={
                            'Content-Type': 'application/json',
                            'Authorization': f'Bearer {provider.api_key}',
                        },
                        json=next_payload,
                        stream=True,
                        timeout=90
                    )
                    next_resp.raise_for_status()
                except Exception as e:
                    update_task_status(task, 'failed', error=str(e))
                    yield json.dumps({'error': f'工具调用后请求失败: {str(e)}'})
                    return

                round_content = []
                round_tool_calls = {}
                round_usage = None
                round_dsml = False
                round_finish = None

                for line in next_resp.iter_lines():
                    if not line:
                        continue
                    line = line.decode('utf-8')
                    if not line.startswith('data: '):
                        continue
                    data_str = line[6:]
                    if data_str == '[DONE]':
                        break
                    try:
                        data = json.loads(data_str)
                        if 'usage' in data:
                            round_usage = data['usage']
                        choices = data.get('choices')
                        if not choices:
                            continue
                        if choices[0].get('finish_reason'):
                            round_finish = choices[0]['finish_reason']
                        delta = choices[0]['delta']
                        content = delta.get('content', '')
                        if content:
                            round_content.append(content)
                            if not round_dsml and 'DSML' in content and looks_like_dsml(''.join(round_content)):
                                round_dsml = True
                                yield json.dumps({'reset': True})
                            if not round_dsml:
                                yield json.dumps({'content': content})
                        for tc_delta in (delta.get('tool_calls') or []):
                            idx = tc_delta.get('index', 0)
                            if idx not in round_tool_calls:
                                round_tool_calls[idx] = {
                                    'id': tc_delta.get('id', '') or '',
                                    'type': 'function',
                                    'function': {'name': '', 'arguments': ''},
                                }
                            fn = tc_delta.get('function') or {}
                            if fn.get('name'):
                                round_tool_calls[idx]['function']['name'] += fn['name']
                            if fn.get('arguments'):
                                round_tool_calls[idx]['function']['arguments'] += fn['arguments']
                        if cache.get(stop_key):
                            update_task_status(task, 'failed', error='用户停止生成')
                            yield json.dumps({'stopped': True})
                            return
                    except (json.JSONDecodeError, KeyError):
                        continue

                if round_usage:
                    final_usage = round_usage

                round_text = ''.join(round_content)
                next_calls = [v for k, v in sorted(round_tool_calls.items())]
                if round_dsml and not next_calls:
                    # 同一轮里模型把调用写成了文本：解析回来当 tool_calls 用
                    parsed_calls = parse_dsml_tool_calls(round_text)
                    if parsed_calls:
                        next_calls = parsed_calls
                        round_dsml = False
                if next_calls and round_no < MAX_TOOL_ROUNDS:
                    tool_calls = next_calls
                    continue
                if next_calls and round_no >= MAX_TOOL_ROUNDS:
                    # 到轮次上限还在要工具：不再执行，拿本轮正文收尾；没有正文就明确报错
                    if round_text.strip():
                        final_content = round_content
                        break
                    update_task_status(task, 'failed', error='工具调用轮次超过上限')
                    yield json.dumps({'error': '搜索轮次过多，已停止，请把问题拆小一点再试'})
                    return

                if looks_like_dsml(round_text):
                    # 极端兜底：模型仍把调用写成了文本。不展示给用户、也不落库
                    logger.error('工具第 %s 轮回答里出现 DSML 文本，已拦截（会话 %s）', round_no, conversation_id)
                    update_task_status(task, 'failed', error='模型工具调用异常，请重试')
                    yield json.dumps({'error': '模型工具调用异常，请重试'})
                    return

                if not round_text.strip():
                    # 空回答：多半是触发了服务端内容过滤（finish_reason=content_filter），别落库一条空消息
                    logger.warning('工具第 %s 轮没有返回正文（finish_reason=%s，会话 %s）', round_no, round_finish, conversation_id)
                    update_task_status(task, 'failed', error='本轮无正文输出（finish_reason=%s）' % round_finish)
                    if round_finish == 'content_filter':
                        yield json.dumps({'error': '回答被服务端内容安全策略拦截（content_filter），换个问法再试'})
                    else:
                        yield json.dumps({'error': '模型这一轮没有返回正文，请重试'})
                    return

                final_content = round_content
                break

            # 保存最终生成的 assistant 消息
            final_assistant = ''.join(final_content)
            if final_usage:
                native_blocks['usage'] = usage_summary(final_usage)
            Message.objects.create(
                conversation=conv,
                role='assistant',
                content=final_assistant,
                model_name=config.model_name,
                prompt_tokens=final_usage.get('prompt_tokens', 0) if final_usage else 0,
                completion_tokens=final_usage.get('completion_tokens', 0) if final_usage else 0,
                total_tokens=final_usage.get('total_tokens', 0) if final_usage else 0,
                blocks=strip_blocks_for_storage(native_blocks)
            )


            update_task_status(task, 'completed')
            if untitled:
                yield json.dumps({'need_title': True})
            return

        else:
            assistant_content = ''.join(full_content)
            assistant_reasoning = ''.join(full_reasoning) if native.get('thinking') else ''

            Message.objects.create(
                conversation=conv,
                role='assistant',
                content=assistant_content,
                reasoning_content=assistant_reasoning,
                model_name=config.model_name,
                prompt_tokens=usage_info.get('prompt_tokens', 0) if usage_info else 0,
                completion_tokens=usage_info.get('completion_tokens', 0) if usage_info else 0,
                total_tokens=usage_info.get('total_tokens', 0) if usage_info else 0,
                blocks=strip_blocks_for_storage(native_blocks)
            )

            update_task_status(task, 'completed')

            if untitled:
                yield json.dumps({'need_title': True})
    finally:                                # <--- 新增
        conv.is_generating = False
        try:
            conv.save(update_fields=['is_generating'])
        except Exception:
            logger.exception('Failed to reset is_generating for conversation %s', conversation_id)






def stop_generation(conversation_id, uid):
    # 检查对话所属权
    try:
        Conversation.objects.get(id=conversation_id, uid_id=uid, is_deleted=False)
    except Conversation.DoesNotExist:
        return False
    # 设置停止标志，有效期 60 秒
    cache.set(f'stop_flag:{conversation_id}', '1', timeout=60)
    return True

def generate_title(conversation_id, uid):
    logger.info(f"generate_title 开始: conv_id={conversation_id}, uid={uid}")
    try:
        conv = Conversation.objects.get(id=conversation_id, uid_id=uid, is_deleted=False)
    except Conversation.DoesNotExist:
        logger.warning(f"generate_title: 对话 {conversation_id} 不存在或不属于用户 {uid}")
        return False
    # 标题已经在首轮流式里由服务端生成（或兜底写好），这里只把结果交回前端，不再调 LLM
    if conv.title and conv.title != '新对话':
        return conv.title

    # 获取首条用户消息作为标题生成的素材
    first_msg = Message.objects.filter(conversation=conv, role='user').first()
    if not first_msg:
        logger.warning(f"generate_title: 对话 {conversation_id} 无用户消息")
        conv.title = "新对话"
        conv.save()
        return False
    # 使用简单方式生成标题（调用 LLM 取摘要）
    try:
        provider = get_default_provider()
        title_model = provider.model_list[0] if provider.model_list else 'kimi-latest'
        headers = {
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {provider.api_key}',
        }
        payload = {
            'model': title_model,
            'messages': [
                {'role': 'system', 'content': '你是一个标题生成器。只输出标题文本，不要任何解释、标点或额外字符。'},
                {'role': 'user', 'content': f'用不超过15个字给以下对话生成一个简短的标题："{first_msg.content}"'}
            ],
            'max_tokens': 20,
            'temperature': 0.5,
        }
        try:
            logger.info(f"generate_title: 请求生成标题，model={title_model}")
            resp = requests.post(
                f'{provider.base_url}/chat/completions',
                headers=headers,
                json=payload,
                timeout=15
            )
            resp.raise_for_status()
            raw_title = resp.json()['choices'][0]['message']['content'].strip().strip('"')
            if not raw_title:
                logger.warning("generate_title: 模型返回空标题，使用截断标题")
                title = first_msg.content[:10] + '...'
            else:
                title = raw_title
            logger.info(f"generate_title: 生成成功，标题='{title}'")
        except Exception as e:
            logger.error(f"generate_title: LLM 请求失败，使用截断标题。错误: {e}")
            title = first_msg.content[:10] + '...'
        conv.title = title
        conv.save()
        return title
    except Exception:
        conv.title = first_msg.content[:10] + '...'
        conv.save()
        logger.info(f"generate_title: 标题已保存为 '{title}'")
        return conv.title

# tool calls,函数名和配置表的name对应上
class InternalToolService:
    @ staticmethod
    def this_is_a_case():
        return {"isok":"true","msg":"test"}

    """
    @staticmethod
    def get_order_status(order_id: str) -> dict:
        # 实现你的业务逻辑
        return {"status": "shipped", "order_id": order_id}
    
    在工具表中的配置:
        ToolDefinition.objects.create(
        name='get_order_status',
        display_name='查询订单状态',
        description='根据订单号查询最新状态',
        parameters_schema={
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "订单号"}
            },
            "required": ["order_id"]
        },
        tool_type='internal'
    )
    """