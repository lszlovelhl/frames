"""补齐 7 张模型表缺失的建表迁移

体检发现 models.py 中 42 张表里有 7 张从未被任何迁移创建（schema 漂移）：
chat_sessions / chat_messages / user_memory / collection_config /
daily_hotlist / raw_dynamic_event / raw_scene。
后果：新库上聊天、长期记忆、采集配置、热榜、原始分镜等链路一调即 500；
且 session_title.py、context_compact.py 在启动时对 chat_sessions 执行
ALTER TABLE ADD COLUMN 必然报 no such table（异常被吞，仅日志可见）。

本迁移只做补建，不动任何既有表。chat_sessions 的 title / summary /
summarized_cnt / preferences 四列由运行时 DDL 补，这里一并建出，
使上述两处启动期 ALTER 变为幂等空转。

Revision ID: 92a26bb438c1
Revises: f2e4d6c8a0b2
Create Date: 2026-11-15

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "92a26bb438c1"
down_revision = "f2e4d6c8a0b2"
branch_labels = None
depends_on = None

_NEW_TABLES = (
    "chat_messages",
    "chat_sessions",
    "collection_config",
    "daily_hotlist",
    "user_memory",
    "raw_dynamic_event",
    "raw_scene",
)


def upgrade() -> None:
    op.create_table(
        "chat_messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("intent", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_chat_messages_session_id"), "chat_messages", ["session_id"], unique=False)

    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False, server_default="web"),
        sa.Column("last_video_id", sa.String(length=64), nullable=True),
        sa.Column("last_job_id", sa.String(length=64), nullable=True),
        # 以下四列原由运行时 ALTER 补，迁移内直接建出以保证幂等
        sa.Column("title", sa.String(length=64), nullable=True),
        sa.Column("summary", sa.Text(), server_default="", nullable=True),
        sa.Column("summarized_cnt", sa.Integer(), server_default="0", nullable=True),
        sa.Column("preferences", sa.Text(), server_default="{}", nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_chat_sessions_user_id"), "chat_sessions", ["user_id"], unique=False)

    op.create_table(
        "collection_config",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("hotlist_enabled", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("keyword_enabled", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("keywords", sa.JSON(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("platforms", sa.JSON(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("max_videos_per_run", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("min_likes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("interval_minutes", sa.Integer(), nullable=False, server_default="60"),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "daily_hotlist",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("date", sa.String(length=10), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("hotlist_type", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=256), nullable=False),
        sa.Column("hot_value", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("rank", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("video_url", sa.String(length=512), nullable=True),
        sa.Column("author", sa.String(length=128), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("ai_summary", sa.Text(), nullable=True),
        sa.Column("collected_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("date", "platform", "title", name="uq_daily_hotlist"),
    )
    op.create_index("ix_daily_hotlist_date_platform", "daily_hotlist", ["date", "platform"], unique=False)

    op.create_table(
        "user_memory",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("memory_type", sa.String(length=32), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("importance", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_user_memory_user_id"), "user_memory", ["user_id"], unique=False)

    op.create_table(
        "raw_dynamic_event",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("video_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=24), nullable=False),
        sa.Column("t_ms", sa.Integer(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("intensity", sa.Float(), nullable=False, server_default="0"),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.ForeignKeyConstraint(["video_id"], ["videos.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("video_id", "seq", name="uq_raw_dyn_event_video_seq"),
    )

    op.create_table(
        "raw_scene",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("video_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("end_ms", sa.Integer(), nullable=False),
        sa.Column("subject", sa.String(length=80), nullable=False),
        sa.Column("action", sa.String(length=80), nullable=False),
        sa.Column("style", sa.String(length=32), nullable=True),
        sa.Column("text_overlay", sa.String(length=120), nullable=True),
        sa.Column("change_note", sa.String(length=120), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.ForeignKeyConstraint(["video_id"], ["videos.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("video_id", "seq", name="uq_raw_scene_video_seq"),
    )


def downgrade() -> None:
    # 回滚只针对本次新建的 7 张表（外键依赖 videos，倒序删）
    op.drop_table("raw_scene")
    op.drop_table("raw_dynamic_event")
    op.drop_index(op.f("ix_user_memory_user_id"), table_name="user_memory")
    op.drop_table("user_memory")
    op.drop_index("ix_daily_hotlist_date_platform", table_name="daily_hotlist")
    op.drop_table("daily_hotlist")
    op.drop_table("collection_config")
    op.drop_index(op.f("ix_chat_sessions_user_id"), table_name="chat_sessions")
    op.drop_table("chat_sessions")
    op.drop_index(op.f("ix_chat_messages_session_id"), table_name="chat_messages")
    op.drop_table("chat_messages")
