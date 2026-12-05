from django.db import models

class Conversation(models.Model):
    uid = models.ForeignKey(
        'login.UserInfo',
        on_delete=models.CASCADE,
        db_column='uid'
    )
    title = models.CharField(max_length=255, blank=True, default='新对话')
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_generating = models.BooleanField(default=False)
    title_source = models.CharField(
        max_length=16,
        default='default',
        choices=[
            ('default', '默认'),
            ('auto', '自动生成'),
            ('auto_fallback', '自动兜底'),
            ('user', '用户修改'),
        ],
        verbose_name='标题来源',
    )

    class Meta:
        ordering = ['-updated_at']


class Message(models.Model):
    ROLE_CHOICES = [
        ('user', '用户'),
        ('assistant', '助手'),
    ]
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE)
    role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    model_name = models.CharField(max_length=100, blank=True, null=True, verbose_name='生成模型')
    reasoning_content = models.TextField(blank=True, default='', verbose_name='思考内容')
    prompt_tokens = models.IntegerField(default=0, verbose_name='提示词 token 数')
    completion_tokens = models.IntegerField(default=0, verbose_name='回答 token 数')
    total_tokens = models.IntegerField(default=0, verbose_name='总 token 数')
    blocks = models.JSONField(
        default=dict,
        blank=True,
        verbose_name='服务端工具块（server_tool_calls / annotations）',
    )

    

    class Meta:
        ordering = ['-created_at']

class ConversationConfig(models.Model):
    conversation = models.OneToOneField(
        Conversation,
        on_delete=models.CASCADE,
        primary_key=True
    )
    model_name = models.CharField(max_length=100, default='deepseek-v4-flash')
    temperature = models.FloatField(default=0.7)
    max_tokens = models.IntegerField(default=24576)
    top_p = models.FloatField(default=1.0)
    presence_penalty = models.FloatField(default=0.0)
    frequency_penalty = models.FloatField(default=0.0)
    web_search_enabled = models.BooleanField(default=False, verbose_name='启用联网搜索')
    tavily_search_enabled = models.BooleanField(default=False, verbose_name='启用Tavily搜索')
    tools_enabled = models.BooleanField(default=False, verbose_name='启用tools')
    thinking_enabled = models.BooleanField(default=False, verbose_name='启用深度思考')
    safety_check_enabled = models.BooleanField(default=False, verbose_name='启用安全校验')
    rev = models.IntegerField(default=0, verbose_name='配置版本号')

class UserPermission(models.Model):
    uid = models.OneToOneField(
        'login.UserInfo',
        on_delete=models.CASCADE,
        primary_key=True,
        db_column='uid'
    )
    is_superadmin = models.BooleanField(default=False)
    can_access_chat = models.BooleanField(default=True)
    can_set_temperature = models.BooleanField(default=False)
    can_set_top_p = models.BooleanField(default=False)
    can_set_presence_penalty = models.BooleanField(default=False)
    can_set_frequency_penalty = models.BooleanField(default=False)
    can_set_max_tokens = models.BooleanField(default=False)

    class Meta:
        db_table = 'user_permission'

class LLMTask(models.Model):
    STATUS_CHOICES = [
        ('pending', '排队中'),
        ('processing', '处理中'),
        ('completed', '已完成'),
        ('failed', '失败'),
    ]
    uid = models.ForeignKey(
        'login.UserInfo',
        on_delete=models.CASCADE,
        db_column='uid'
    )
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE)
    model_name = models.CharField(max_length=100)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'llm_task'


class ChatUserDefault(models.Model):
    """用户级聊天默认配置。

    新会话创建时从这里继承参数（last-used wins），
    用户不用每开一个会话都重新调一遍模型和开关。
    """

    uid = models.OneToOneField(
        'login.UserInfo',
        on_delete=models.CASCADE,
        primary_key=True,
        db_column='uid'
    )
    config = models.JSONField(default=dict, blank=True, verbose_name='默认配置')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'chat_user_default'
        verbose_name = '聊天默认配置'
        verbose_name_plural = verbose_name

    def __str__(self):
        return f'{self.uid_id} 的默认配置'


class ChatSetting(models.Model):
    """聊天运行时配置（出厂默认值等）。改完即时生效，不需要重启服务。"""

    key = models.CharField(max_length=100, primary_key=True, verbose_name='配置键')
    value = models.TextField(blank=True, default='', verbose_name='配置值')
    remark = models.CharField(max_length=255, blank=True, default='', verbose_name='说明')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'chat_setting'
        verbose_name = '聊天配置'
        verbose_name_plural = verbose_name

    def __str__(self):
        return self.key

