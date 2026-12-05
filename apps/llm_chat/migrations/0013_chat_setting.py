from django.db import migrations, models


class Migration(migrations.Migration):
    """阶段 3A：新增 ChatSetting，用来存出厂默认参数（suadmin 页面后续可编辑）。"""

    dependencies = [
        ('llm_chat', '0012_chat_stage0'),
    ]

    operations = [
        migrations.CreateModel(
            name='ChatSetting',
            fields=[
                ('key', models.CharField(max_length=100, primary_key=True, serialize=False, verbose_name='配置键')),
                ('value', models.TextField(blank=True, default='', verbose_name='配置值')),
                ('remark', models.CharField(blank=True, default='', max_length=255, verbose_name='说明')),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'verbose_name': '聊天配置',
                'verbose_name_plural': '聊天配置',
                'db_table': 'chat_setting',
            },
        ),
    ]
