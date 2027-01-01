import argparse
import logging
import os
import re
import sys
import tomllib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import sleep
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import markdown
from google import genai
from google.genai import types
from google.genai.errors import APIError

from activity_digest.ai import (
    run_stage1_inspector,
    run_stage2_writer,
    run_stage3_editor,
)
from activity_digest.collectors import SourceDocument, github, notion

TOKYO_TZ = ZoneInfo("Asia/Tokyo")
FIXED_DISCLOSURE = "※ この記事はAIによって自動生成されており、事実と異なる内容を含む可能性があります。公開は人間が内容を確認したうえで行います。"
WORDPRESS_DEFAULT_FIELDS = {
    "categories",
    "tags",
    "author",
    "comment_status",
    "ping_status",
    "format",
}

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("activity-digest")
# httpx は INFO でリクエスト URL を記録し、非公開リポジトリ名やデータソース ID が公開ログに残るため抑止する
for _noisy_logger in ("httpx", "httpcore"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)


class PipelineStageError(Exception):
    def __init__(self, stage: str) -> None:
        super().__init__(stage)
        self.stage = stage


@contextmanager
def pipeline_stage(stage: str) -> Generator[None]:
    try:
        yield
    except Exception as error:
        raise PipelineStageError(stage) from error


def load_env(env_path: Path | None = None) -> None:
    path = env_path or Path(".env")
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def load_config(config_path: str | Path = "config.toml") -> dict[str, Any]:
    path = Path(config_path)
    if not path.is_file():
        raise FileNotFoundError(f"設定ファイルが見つからない: {path}")
    with path.open("rb") as config_file:
        return tomllib.load(config_file)


def _range_result(
    start_day: date, end_day: date, zone: ZoneInfo
) -> tuple[datetime, datetime, str]:
    if start_day > end_day:
        raise ValueError("開始日は終了日以前でなければならない")
    if end_day - start_day == timedelta(days=6) and start_day.weekday() == 0:
        year, week, _ = start_day.isocalendar()
        suffix = f"{year}-w{week:02d}"
    else:
        suffix = f"{start_day:%Y%m%d}-{end_day:%Y%m%d}"
    return (
        datetime.combine(start_day, time.min, tzinfo=zone),
        datetime.combine(end_day, time.max, tzinfo=zone),
        suffix,
    )


def get_target_range(
    config: dict[str, Any],
    target_week: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    ref_date: datetime | None = None,
    tz: ZoneInfo | None = None,
) -> tuple[datetime, datetime, str]:
    zone = tz or TOKYO_TZ
    now = (ref_date or datetime.now(zone)).astimezone(zone)

    if bool(from_date) != bool(to_date):
        raise ValueError("--from と --to は同時に指定する")
    if from_date and to_date:
        try:
            return _range_result(
                date.fromisoformat(from_date), date.fromisoformat(to_date), zone
            )
        except ValueError as error:
            raise ValueError("--from と --to は YYYY-MM-DD 形式で指定する") from error

    if target_week:
        if target_week == "current":
            monday = now.date() - timedelta(days=now.weekday())
        elif target_week == "last":
            monday = now.date() - timedelta(days=now.weekday() + 7)
        elif re.fullmatch(r"\d{4}-W\d{2}", target_week):
            year, week = map(int, target_week.split("-W"))
            try:
                monday = date.fromisocalendar(year, week, 1)
            except ValueError as error:
                raise ValueError("存在しない ISO 週が指定された") from error
        else:
            raise ValueError(
                "--target-week は last、current、YYYY-Www のいずれかで指定する"
            )
        return _range_result(monday, monday + timedelta(days=6), zone)

    period = config.get("period", {})
    days = int(period.get("days", 7))
    end_offset_days = int(period.get("end_offset_days", 1))
    if days < 1 or end_offset_days < 0:
        raise ValueError("period.days は1以上、end_offset_days は0以上で指定する")
    end_day = now.date() - timedelta(days=end_offset_days)
    return _range_result(end_day - timedelta(days=days - 1), end_day, zone)


def get_target_week_range(
    target_week: str | None = None,
    ref_date: datetime | None = None,
    tz: ZoneInfo | None = None,
) -> tuple[datetime, datetime, str]:
    return get_target_range({}, target_week or "last", ref_date=ref_date, tz=tz)


def resolve_model(config: dict[str, Any], stage_key: str | None = None) -> str:
    gemini_config = config.get("gemini", {})
    global_model = os.getenv("GEMINI_MODEL") or gemini_config.get(
        "model", "gemini-3.7-flash"
    )
    return (
        str(gemini_config.get(stage_key, global_model))
        if stage_key
        else str(global_model)
    )


def generate_stage(
    config: dict[str, Any], stage: int, generate: Callable[[str], str]
) -> str:
    settings = config.get("gemini", {})
    primary = resolve_model(config, f"stage{stage}_model")
    backups: list[Any] = settings.get("fallback_models", [])
    retries = settings.get("retry_count", 0)
    delay = settings.get("retry_delay_seconds", 30)
    if type(retries) is not int or retries < 0:
        raise ValueError("retry_count must be a non-negative integer")
    if type(delay) is not int or delay < 1:
        raise ValueError("retry_delay_seconds must be a positive integer")
    if type(backups) is not list or not all(
        isinstance(name, str) and name.strip() == name and name for name in backups
    ):
        raise ValueError("fallback_models must be a list of model names")

    models = list(dict.fromkeys([primary, *backups]))
    for model in models:
        for attempt in range(retries + 1):
            logger.info("Stage %d model=%s attempt=%d", stage, model, attempt + 1)
            try:
                return generate(model)
            except APIError as exc:
                if exc.code != 503:
                    raise
                if attempt < retries:
                    sleep(delay)
                elif model == models[-1]:
                    raise
    raise RuntimeError("No Gemini model configured")


def format_article_title(start_dt: datetime, end_dt: datetime) -> str:
    return f"{start_dt:%Y-%m-%d}〜{end_dt:%Y-%m-%d}の活動記録"


def format_article_markdown(
    title: str, content: str, disclosure: str = FIXED_DISCLOSURE
) -> str:
    return f"# {title}\n\n" + format_article_body(content, disclosure)


def format_article_body(content: str, disclosure: str = FIXED_DISCLOSURE) -> str:
    # WordPress はタイトルを別フィールドで表示するため、本文にはタイトル見出しを含めない
    required_disclosure = disclosure.strip() or FIXED_DISCLOSURE
    return f"{content.strip()}\n\n---\n\n{required_disclosure}\n"


def publish_wordpress_draft(
    wp_url: str,
    username: str,
    app_password: str,
    slug: str,
    title: str,
    content: str,
    post_defaults: dict[str, Any] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    base = wp_url.rstrip("/")
    if base.endswith("/wp-json"):
        base = f"{base}/wp/v2"
    elif not base.endswith("/wp/v2"):
        base = f"{base}/wp-json/wp/v2"
    http_client = client or httpx.Client(timeout=20.0)
    try:
        response = http_client.get(
            f"{base}/posts?slug={slug}&status=any", auth=(username, app_password)
        )
        response.raise_for_status()
        result: Any = response.json()
        posts = cast(list[dict[str, Any]], result) if isinstance(result, list) else []
        # 人が公開・予約した記事を下書きへ戻して編集内容を失わないよう、上書きせず止める
        if posts and posts[0].get("status") != "draft":
            raise RuntimeError(
                f"slug {slug} の投稿は既に {posts[0].get('status')} 状態のため更新しない"
            )
        payload = {
            key: value
            for key, value in (post_defaults or {}).items()
            if key in WORDPRESS_DEFAULT_FIELDS
        }
        payload.update(
            {
                "title": title,
                "content": markdown.markdown(content),
                "status": "draft",
            }
        )
        url = f"{base}/posts/{posts[0]['id']}" if posts else f"{base}/posts"
        if not posts:
            payload["slug"] = slug
        response = http_client.post(url, auth=(username, app_password), json=payload)
        if response.status_code not in (200, 201):
            raise RuntimeError(
                f"WordPress API error {response.status_code}: {response.text}"
            )
        return response.json()
    finally:
        if client is None:
            http_client.close()


def dump_intermediate(dump_dir: str | None, name: str, text: str) -> None:
    if dump_dir is None:
        return
    path = Path(dump_dir) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def run_pipeline(
    config_path: str = "config.toml",
    target_week: str | None = None,
    publish: bool = False,
    output_override: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    dump_dir: str | None = None,
    ref_date: datetime | None = None,
    genai_client: Any | None = None,
    http_client: httpx.Client | None = None,
) -> str | None:
    with pipeline_stage("setup"):
        load_env()
        config = load_config(config_path)
        try:
            timezone = ZoneInfo(str(config.get("timezone", "Asia/Tokyo")))
        except ZoneInfoNotFoundError:
            logger.warning("未知のタイムゾーン。Asia/Tokyo を使用する")
            timezone = TOKYO_TZ

        start_dt, end_dt, slug_suffix = get_target_range(
            config, target_week, from_date, to_date, ref_date, timezone
        )
        wordpress_config = config.get("wordpress", {})
        weekly_slug = (
            f"{wordpress_config.get('slug_prefix', 'activity-digest')}-{slug_suffix}"
        )
        title = format_article_title(start_dt, end_dt)

    with pipeline_stage("collect"):
        documents: list[SourceDocument] = []
        for collector in (github, notion):
            documents.extend(
                collector.collect(config, start_dt, end_dt, client=http_client)
            )
    if not documents:
        logger.info("No activity records found for %s. Skipping.", slug_suffix)
        return None
    for document in documents:
        logger.info(
            "Source %s: %d records collected", document.name, len(document.records)
        )
    dump_intermediate(
        dump_dir,
        "sources.md",
        "\n\n".join(document.to_markdown() for document in documents),
    )

    prompt_config = config.get("prompts", {})
    with pipeline_stage("stage1-inspector"):
        ai_client = genai_client or genai.Client(
            api_key=os.getenv("GEMINI_API_KEY"),
            # SDK とパイプラインの二重リトライを避ける。
            http_options=types.HttpOptions(
                retry_options=types.HttpRetryOptions(attempts=1)
            ),
        )
        material = generate_stage(
            config,
            1,
            lambda model: run_stage1_inspector(
                ai_client,
                model,
                documents,
                prompt_path=prompt_config.get("inspector", "prompts/inspector.md"),
            ),
        )
    dump_intermediate(dump_dir, "stage1.md", material)
    if not material:
        logger.info("Stage 1 kept no publishable material. Skipping.")
        return None
    logger.info("Stage 1 completed")
    with pipeline_stage("stage2-writer"):
        draft = generate_stage(
            config,
            2,
            lambda model: run_stage2_writer(
                ai_client,
                model,
                material,
                f"{start_dt:%Y-%m-%d}〜{end_dt:%Y-%m-%d}",
                prompt_path=prompt_config.get("writer", "prompts/writer.md"),
            ),
        )
    dump_intermediate(dump_dir, "stage2.md", draft)
    logger.info("Stage 2 completed")
    with pipeline_stage("stage3-editor"):
        content = generate_stage(
            config,
            3,
            lambda model: run_stage3_editor(
                ai_client,
                model,
                draft,
                prompt_path=prompt_config.get("editor", "prompts/editor.md"),
            ),
        )
    dump_intermediate(dump_dir, "stage3.md", content)
    logger.info("Stage 3 completed")
    disclosure = str(config.get("disclosure", FIXED_DISCLOSURE))
    final_markdown = format_article_markdown(title, content, disclosure)

    with pipeline_stage("write-output"):
        output_path = Path(
            output_override
            or (Path(config.get("output_dir", "artifacts")) / f"{weekly_slug}.md")
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(final_markdown, encoding="utf-8")

    if publish:
        with pipeline_stage("publish"):
            wp_url = os.getenv("WORDPRESS_URL")
            wp_user = os.getenv("WORDPRESS_USERNAME")
            wp_password = os.getenv("WORDPRESS_APP_PASSWORD")
            if not (wp_url and wp_user and wp_password):
                raise ValueError("WordPress credentials not configured")
            publish_wordpress_draft(
                wp_url,
                wp_user,
                wp_password,
                weekly_slug,
                title,
                format_article_body(content, disclosure),
                wordpress_config.get("post_defaults", {}),
                client=http_client,
            )
        logger.info("WordPress draft saved")
    return final_markdown


def report_failure(error: Exception, detailed: bool) -> None:
    stage = error.stage if isinstance(error, PipelineStageError) else "unknown"
    cause = error.__cause__ if isinstance(error, PipelineStageError) else error
    if detailed:
        logger.error("Pipeline failed at %s", stage, exc_info=cause)
        return
    # 公開される Actions のログには API の応答本文や活動内容を含み得る例外メッセージを出さない
    logger.error(
        "Pipeline failed at %s: %s", stage, type(cause).__name__ if cause else "-"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Activity Digest Pipeline")
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--target-week", default=None)
    parser.add_argument("--from", dest="from_date", default=None)
    parser.add_argument("--to", dest="to_date", default=None)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--output", default=None)
    parser.add_argument(
        "--dump-dir",
        default=None,
        help="Source document と各段階の出力を書き出すディレクトリ。ローカル確認用",
    )
    args = parser.parse_args()
    try:
        run_pipeline(
            args.config,
            args.target_week,
            args.publish,
            args.output,
            args.from_date,
            args.to_date,
            dump_dir=args.dump_dir,
        )
    except Exception as error:
        report_failure(error, detailed=os.getenv("GITHUB_ACTIONS") != "true")
        sys.exit(1)


if __name__ == "__main__":
    main()
