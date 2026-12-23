from django.db import models
from django.utils import timezone


class SyncState(models.Model):
    """每个用户一条同步版本号：该用户任何写操作（备忘/分类增改删）都 +1。"""

    owner = models.OneToOneField(
        'login.UserInfo',
        on_delete=models.CASCADE,
        related_name='toolbox_sync_state',
        verbose_name='用户',
    )
    revision = models.BigIntegerField(default=0, verbose_name='同步版本号')
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'tbx_sync_state'
        verbose_name = '工具盒同步状态'
        verbose_name_plural = verbose_name

    def __str__(self):
        return f'{self.owner_id}: r{self.revision}'


class Category(models.Model):
    """备忘分类。client_uuid 由客户端生成，作为同步时的业务主键。"""

    owner = models.ForeignKey(
        'login.UserInfo',
        on_delete=models.CASCADE,
        related_name='toolbox_categories',
        verbose_name='用户',
    )
    client_uuid = models.CharField(max_length=64, verbose_name='客户端UUID')
    name = models.CharField(max_length=32, verbose_name='分类名')
    color_hex = models.CharField(max_length=9, default='#2b7de9', verbose_name='颜色')
    sort_order = models.IntegerField(default=0, verbose_name='排序')
    is_deleted = models.BooleanField(default=False, verbose_name='已删除')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'tbx_category'
        unique_together = [('owner', 'client_uuid')]
        verbose_name = '工具盒分类'
        verbose_name_plural = verbose_name

    def __str__(self):
        return f'{self.name} ({self.owner_id})'


class Memo(models.Model):
    """备忘。tags 存标签名数组（同步时随备忘整体走，不单独建标签表）。"""

    owner = models.ForeignKey(
        'login.UserInfo',
        on_delete=models.CASCADE,
        related_name='toolbox_memos',
        verbose_name='用户',
    )
    client_uuid = models.CharField(max_length=64, verbose_name='客户端UUID')
    title = models.CharField(max_length=200, verbose_name='标题')
    content = models.TextField(blank=True, default='', verbose_name='详情')
    remind_at = models.DateTimeField(null=True, blank=True, verbose_name='提醒时间')
    all_day = models.BooleanField(default=False, verbose_name='只到日')
    is_done = models.BooleanField(default=False, verbose_name='已完成')
    category = models.ForeignKey(
        'toolbox.Category',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='memos',
        verbose_name='分类',
    )
    tags = models.JSONField(default=list, blank=True, verbose_name='标签')
    is_deleted = models.BooleanField(default=False, verbose_name='已删除')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'tbx_memo'
        unique_together = [('owner', 'client_uuid')]
        indexes = [models.Index(fields=['owner', 'is_deleted', 'remind_at'], name='tbx_memo_owner_idx')]
        verbose_name = '工具盒备忘'
        verbose_name_plural = verbose_name

    def __str__(self):
        return f'{self.title} ({self.owner_id})'
