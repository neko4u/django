from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    """阶段 0：只加字段与表，不改任何业务流程。

    - Message.blocks            存 DeepSeek 服务端工具块（server_tool_calls / annotations）
    - Conversation.title_source 区分标题来源，避免自动生成覆盖用户手改的名字
    - ConversationConfig.thinking_enabled / safety_check_enabled / rev
    - ChatUserDefault           用户级默认配置，新建会话时继承
    """

    dependencies = [
        ('login', '0007_alter_userinfo_email'),
        ('llm_chat', '0011_auto_20260610_2102'),
    ]

    operations = [
        migrations.AddField(
            model_name='conversation',
            name='title_source',
            field=models.CharField(
                choices=[
                    ('default', '默认'),
                    ('auto', '自动生成'),
                    ('auto_fallback', '自动兜底'),
                    ('user', '用户修改'),
                ],
                default='default',
                max_length=16,
                verbose_name='标题来源',
            ),
        ),
        migrations.AddField(
            model_name='message',
            name='blocks',
            field=models.JSONField(
                blank=True,
                default=dict,
                verbose_name='服务端工具块（server_tool_calls / annotations）',
            ),
        ),
        migrations.AddField(
            model_name='conversationconfig',
            name='thinking_enabled',
            field=models.BooleanField(default=False, verbose_name='启用深度思考'),
        ),
        migrations.AddField(
            model_name='conversationconfig',
            name='safety_check_enabled',
            field=models.BooleanField(default=False, verbose_name='启用安全校验'),
        ),
        migrations.AddField(
            model_name='conversationconfig',
            name='rev',
            field=models.IntegerField(default=0, verbose_name='配置版本号'),
        ),
        migrations.CreateModel(
            name='ChatUserDefault',
            fields=[
                ('uid', models.OneToOneField(
                    db_column='uid',
                    on_delete=django.db.models.deletion.CASCADE,
                    primary_key=True,
                    serialize=False,
                    to='login.userinfo',
                )),
                ('config', models.JSONField(blank=True, default=dict, verbose_name='默认配置')),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'verbose_name': '聊天默认配置',
                'verbose_name_plural': '聊天默认配置',
                'db_table': 'chat_user_default',
            },
        ),
    ]