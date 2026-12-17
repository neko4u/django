import json
from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from login.decorators import login_required_api
from .decorators import (
    require_chat_access,
    superadmin_required_api,
)
from . import services
from .models import UserPermission, LLMTask
from login.decorators import login_required_view
from apps.llm_config.models import LLMProvider
from django.views.decorators.http import require_GET
from .tool_service import ToolManager
from .models import Conversation


@login_required_view
def chat_page(request):
    return render(request, 'chat.html')

@csrf_exempt
@login_required_api
@require_chat_access
def new_conversation(request):
    if request.method != 'POST':
        return JsonResponse({'error': '方法不允许'}, status=405)
    uid = request.session['info']['uid']
    conv = services.create_conversation(uid)
    return JsonResponse({'conversation_id': conv.id})


@csrf_exempt
@login_required_api
@require_chat_access
def list_conversations(request):
    uid = request.session['info']['uid']
    convs = services.get_conversations(uid)
    data = [{
        'id': c.id,
        'title': c.title,
        'updated_at': c.updated_at.isoformat(),
    } for c in convs]
    return JsonResponse(data, safe=False)


@csrf_exempt
@login_required_api
@require_chat_access
def send_message(request, conversation_id):
    if request.method != 'POST':
        return JsonResponse({'error': '方法不允许'}, status=405)
    try:
        body = json.loads(request.body.decode('utf-8'))
        user_message = body.get('message', '')
        enable_tool_calls = body.get('enable_tool_calls', False)
    except Exception:
        return JsonResponse({'error': '请求格式错误'}, status=400)
    if not user_message:
        return JsonResponse({'error': '消息不能为空'}, status=400)
    uid = request.session['info']['uid']

    # 发送时带上未落盘的配置改动：同一请求内先落库再生成，保证「用了什么 = 存了什么」
    config_patch = body.get('config_patch')
    if isinstance(config_patch, dict) and config_patch:
        perm_error = _patch_permission_error(uid, config_patch)
        if perm_error:
            return perm_error
        save_status, save_payload = services.update_config(
            conversation_id, uid, config_patch, rev=body.get('rev'),
        )
        if save_status == 'not_found':
            return JsonResponse({'error': '对话不存在或无权操作'}, status=404)
        if save_status == 'conflict':
            return JsonResponse({
                'error': '配置已在别处修改，请刷新后重试',
                'rev': save_payload['rev'],
                'config': save_payload['config'],
            }, status=409)


    def event_stream():
        try:
            for chunk in services.send_message_stream(conversation_id, uid, user_message,enable_tool_calls=enable_tool_calls):
                yield f"data: {chunk}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'error': f'服务器内部错误2: {str(e)}'})}\n\n"

    response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'
    return response


@csrf_exempt
@login_required_api
@require_chat_access
def get_messages(request, conversation_id):
    uid = request.session['info']['uid']
    msgs = services.get_messages(conversation_id, uid)
    if msgs is None:
        return JsonResponse({'error': '对话不存在'}, status=404)
    msgs = msgs.order_by('created_at')
    try:
        conv = Conversation.objects.get(id=conversation_id)
        is_generating = conv.is_generating
    except Conversation.DoesNotExist:
        is_generating = False
    data = {
        'is_ok' : True,
        'messages' : [{
            'role': m.role,
            'content': m.content,
            'created_at': m.created_at.isoformat(),
            'blocks': m.blocks or {},
            'reasoning_content': m.reasoning_content or '',
        } for m in msgs],
        'is_generating' : is_generating
    }
    return JsonResponse(data, safe=False)


@csrf_exempt
@login_required_api
@require_chat_access
def rename_conversation(request, conversation_id):
    if request.method != 'PATCH':
        return JsonResponse({'error': '方法不允许'}, status=405)
    try:
        body = json.loads(request.body.decode('utf-8'))
        new_title = body.get('title', '').strip()
    except:
        return JsonResponse({'error': '请求格式错误'}, status=400)
    if not new_title:
        return JsonResponse({'error': '标题不能为空'}, status=400)
    uid = request.session['info']['uid']
    success = services.rename_conversation(conversation_id, uid, new_title)
    if not success:
        return JsonResponse({'error': '对话不存在或无权操作'}, status=404)
    return JsonResponse({'status': 'ok'})


@csrf_exempt
@login_required_api
@require_chat_access
def delete_conversation(request, conversation_id):
    if request.method != 'DELETE':
        return JsonResponse({'error': '方法不允许'}, status=405)
    uid = request.session['info']['uid']
    success = services.delete_conversation(conversation_id, uid)
    if not success:
        return JsonResponse({'error': '对话不存在或无权操作'}, status=404)
    return JsonResponse({'status': 'ok'})


@csrf_exempt
@login_required_api
@require_chat_access
def get_config(request, conversation_id):
    uid = request.session['info']['uid']
    config = services.get_config(conversation_id, uid)
    if config is None:
        return JsonResponse({'error': '对话不存在'}, status=404)
    return JsonResponse(config)


def _patch_permission_error(uid, patch):
    """检查 patch 里是否含无权修改的参数；有权或无需校验时返回 None。"""
    try:
        perm = UserPermission.objects.get(uid=uid)
    except UserPermission.DoesNotExist:
        return JsonResponse({'error': '无权限'}, status=403)

    allowed_map = {
        'temperature': perm.can_set_temperature,
        'max_tokens': perm.can_set_max_tokens,
        'top_p': perm.can_set_top_p,
        'presence_penalty': perm.can_set_presence_penalty,
        'frequency_penalty': perm.can_set_frequency_penalty,
    }
    for field, allowed in allowed_map.items():
        if field in patch and not allowed:
            return JsonResponse({'error': f'无权修改参数 {field}'}, status=403)
    return None


@csrf_exempt
@login_required_api
def update_config(request, conversation_id):
    """保存会话配置。

    请求体：{"patch": {...}, "rev": N}
    为兼容旧前端：没有 patch 字段时，整个 body（去掉 rev）当作 patch。
    rev 不匹配返回 409 + 最新配置，前端据此刷新面板。
    """
    uid = request.session['info']['uid']
    if request.method != 'POST':
        return JsonResponse({'error': '方法不允许'}, status=405)

    try:
        body = json.loads(request.body.decode('utf-8'))
    except Exception:
        return JsonResponse({'error': '请求格式错误'}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({'error': '请求格式错误'}, status=400)

    patch = body.get('patch')
    if not isinstance(patch, dict):
        patch = {k: v for k, v in body.items() if k not in ('patch', 'rev')}

    perm_error = _patch_permission_error(uid, patch)
    if perm_error:
        return perm_error

    if not patch:
        return JsonResponse({'error': '无有效参数'}, status=400)

    save_status, save_payload = services.update_config(conversation_id, uid, patch, rev=body.get('rev'))
    if save_status == 'not_found':
        return JsonResponse({'error': '对话不存在或无权操作'}, status=404)
    if save_status == 'conflict':
        return JsonResponse({
            'error': '配置已在别处修改',
            'rev': save_payload['rev'],
            'config': save_payload['config'],
        }, status=409)

    return JsonResponse({
        'status': 'ok',
        'rev': save_payload['rev'],
        'config': save_payload['config'],
    })


@csrf_exempt
@login_required_api
@require_chat_access
def reset_config(request, conversation_id):
    """恢复出厂默认参数（不重置模型）。"""
    if request.method != 'POST':
        return JsonResponse({'error': '方法不允许'}, status=405)
    uid = request.session['info']['uid']

    save_status, save_payload = services.reset_config(conversation_id, uid)
    if save_status == 'not_found':
        return JsonResponse({'error': '对话不存在或无权操作'}, status=404)

    return JsonResponse({
        'status': 'ok',
        'rev': save_payload['rev'],
        'config': save_payload['config'],
    })



@csrf_exempt
@login_required_api
@require_chat_access
def stop_generation(request):
    if request.method != 'POST':
        return JsonResponse({'error': '方法不允许'}, status=405)
    try:
        body = json.loads(request.body.decode('utf-8'))
        conversation_id = body.get('conversation_id')
    except:
        return JsonResponse({'error': '请求格式错误'}, status=400)
    if not conversation_id:
        return JsonResponse({'error': '缺少 conversation_id'}, status=400)
    uid = request.session['info']['uid']
    success = services.stop_generation(conversation_id, uid)
    if not success:
        return JsonResponse({'error': '对话不存在或无权操作'}, status=404)
    return JsonResponse({'status': 'ok'})


@csrf_exempt
@login_required_api
@require_chat_access
def generate_title(request, conversation_id):
    if request.method != 'POST':
        return JsonResponse({'error': '方法不允许'}, status=405)
    uid = request.session['info']['uid']
    title = services.generate_title(conversation_id, uid)
    if not title:
        return JsonResponse({'error': '生成标题失败'}, status=400)
    return JsonResponse({'title': title})


# 管理员视图
@login_required_api
@superadmin_required_api
def admin_tasks_page(request):
    return render(request, 'admin_tasks.html')


@login_required_api
@superadmin_required_api
def admin_tasks_data(request):
    tasks = LLMTask.objects.all().order_by('-created_at')
    data = []
    for t in tasks:
        data.append({
            'id': t.id,
            'uid': t.uid_id,
            'conversation_id': t.conversation_id,
            'model_name': t.model_name,
            'status': t.status,
            'created_at': t.created_at.isoformat(),
            'finished_at': t.finished_at.isoformat() if t.finished_at else None,
            'error_message': t.error_message,
        })
    return JsonResponse(data, safe=False)

@login_required_api
def get_permissions(request):
    uid = request.session['info']['uid']
    try:
        perm = UserPermission.objects.get(uid=uid)
    except UserPermission.DoesNotExist:
        perm = None
    data = {
        'can_access_chat': perm.can_access_chat if perm else False,
        'can_set_temperature': perm.can_set_temperature if perm else False,
        'can_set_top_p': perm.can_set_top_p if perm else False,
        'can_set_presence_penalty': perm.can_set_presence_penalty if perm else False,
        'can_set_frequency_penalty': perm.can_set_frequency_penalty if perm else False,
        'can_set_max_tokens': perm.can_set_max_tokens if perm else False,
        'can_set_model': True,
        'is_superadmin': perm.is_superadmin if perm else False,
    }
    return JsonResponse(data)

@require_GET
@login_required_api
def get_models(request):
    """可选模型列表 + 每个模型的能力位。

    能力位一次给全，前端不用再为每个开关单独发一次请求：
      native_web_search  支持 DeepSeek 服务端联网（deepseek_web_search）
      read_url           支持阅读链接（deepseek_read_url）
      thinking           支持 thinking 参数（深度思考）
      tavily             支持 Tavily 函数工具
      tool_calls         支持 function calling
    """
    providers = LLMProvider.objects.filter(is_active=True)
    models = []
    seen = set()
    for p in providers:
        model_config = p.model_config or {}
        for m in (p.model_list or []):
            if m in seen:
                continue
            seen.add(m)
            cfg = model_config.get(m) or {}
            models.append({
                'id': m,
                'name': cfg.get('display_name') or m,
                'provider': p.provider_name,
                'capabilities': {
                    'native_web_search': bool(cfg.get('native_web_search')),
                    'read_url': bool(cfg.get('read_url')),
                    'thinking': bool(cfg.get('thinking')),
                    'tavily': bool(cfg.get('tavily_search')),
                    'tool_calls': bool(cfg.get('tool_calls')),
                },
            })
    return JsonResponse(models, safe=False)


@login_required_api
def web_search_check(request):
    model_name = request.GET.get('model_name', '')
    supported = False
    if model_name:
        from apps.llm_config.models import LLMProvider
        providers = LLMProvider.objects.filter(is_active=True)
        for p in providers:
            if model_name in p.model_list:
                model_cfg = p.model_config.get(model_name, {})
                supported = model_cfg.get('web_search', False)
                break
    return JsonResponse({'supported': supported})

@login_required_api
def tavily_search_check(request):
    model_name = request.GET.get('model_name', '')
    supported = False
    if model_name:
        from apps.llm_config.models import LLMProvider
        providers = LLMProvider.objects.filter(is_active=True)
        for p in providers:
            if model_name in p.model_list:
                model_cfg = p.model_config.get(model_name, {})
                supported = model_cfg.get('tavily_search', False)
                break
    return JsonResponse({'supported': supported})

@login_required_api
def tool_calls_check(request):
    model_name = request.GET.get('model_name', '')
    supported = False
    if model_name:
        from apps.llm_config.models import LLMProvider
        providers = LLMProvider.objects.filter(is_active=True)
        for p in providers:
            if model_name in p.model_list:
                model_cfg = p.model_config.get(model_name, {})
                supported = model_cfg.get('tool_calls', False)
                break
    return JsonResponse({'supported': supported})


@require_GET
@login_required_api
def tool_call_check(request):
    model_name = request.GET.get('model_name', '')
    supported = False
    if model_name:
        providers = LLMProvider.objects.filter(is_active=True)
        for p in providers:
            if model_name in p.model_list:
                model_cfg = p.model_config.get(model_name, {})
                supported = model_cfg.get('support_tool_calls', False)
                break
    return JsonResponse({'supported': supported})