#!/usr/bin/env python3
"""
Module to generate Snowflake ALTER statements (tags) and COMMENT statements (descriptions)
from catalog data
"""

import logging
from typing import Dict, List, Optional, Tuple, Set
from datetime import datetime

logger = logging.getLogger(__name__)


# ============================================================
# DESCRIPTIONS
# Syncs Catalog descriptions to Snowflake comments.
#
# Catalog returns three description fields for tables and columns:
#   - descriptionRaw       : the description written in Catalog (may contain Markdown)
#   - externalDescription  : the description ingested from the source (dbt, Coalesce,
#                            or the Snowflake comment itself)
#   - description          : descriptionRaw, falling back to externalDescription
#
# descriptionRaw is pushed, and skipped when identical to externalDescription because
# that text already came from the source. AI-generated descriptions are included unless
# configure_descriptions(include_generated=False) is set.
#
# SQL produced:
#   COMMENT ON TABLE|VIEW <db>.<schema>.<object> IS '<description>';
#   COMMENT ON COLUMN <db>.<schema>.<object>.<column> IS '<description>';
# Newlines are written as \n escapes so every statement stays on one line.
# ============================================================

_CONFIG = {
    "enabled": True,
    "include_generated": True,
}


def configure_descriptions(enabled: bool = True, include_generated: bool = True) -> None:
    """
    Configure description syncing for this run

    Args:
        enabled: Set False to skip descriptions entirely (tags only)
        include_generated: Set False to skip AI-generated Catalog descriptions
    """
    _CONFIG["enabled"] = enabled
    _CONFIG["include_generated"] = include_generated


def descriptions_enabled() -> bool:
    """Return True when description syncing is turned on"""
    return _CONFIG["enabled"]


def get_sync_description(entity: Dict) -> Optional[str]:
    """
    Return the description to push to Snowflake for a table or column, or None

    Args:
        entity: Table or column object from the Catalog API

    Returns:
        Description text, or None when there is nothing to sync
    """
    if not _CONFIG["enabled"] or not entity:
        return None

    raw = (entity.get("descriptionRaw") or "").strip()
    if not raw:
        return None

    external = (entity.get("externalDescription") or "").strip()
    if raw == external:
        # Already came from the source (e.g. the existing Snowflake comment)
        return None

    if entity.get("isDescriptionGenerated") and not _CONFIG["include_generated"]:
        return None

    return raw


def escape_comment_value(value: str) -> str:
    """
    Escape text for a single-quoted Snowflake string literal.
    Snowflake treats backslash as an escape character, so backslashes are doubled first,
    then single quotes are doubled, then newlines and tabs become escape sequences.
    """
    if not value:
        return ""
    return (
        value.replace("\\", "\\\\")
        .replace("'", "''")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
        .replace("\t", "\\t")
    )


def get_object_type(table_info: Dict) -> str:
    """
    Map the Catalog tableType to the Snowflake object keyword used in COMMENT/ALTER

    Args:
        table_info: Table object from the Catalog API

    Returns:
        "MATERIALIZED VIEW", "VIEW" or "TABLE"
    """
    table_type = str(table_info.get("tableType") or "").upper()
    if "MATERIALIZED" in table_type:
        return "MATERIALIZED VIEW"
    if "VIEW" in table_type:
        return "VIEW"
    return "TABLE"


def get_full_table_name(table_info: Dict) -> Optional[str]:
    """Return DATABASE.SCHEMA.OBJECT, or None if metadata is missing"""
    schema = table_info.get("schema", {}) or {}
    database = schema.get("database", {}) or {}
    if not database.get("name") or not schema.get("name") or not table_info.get("name"):
        return None
    return f"{database.get('name')}.{schema.get('name')}.{table_info.get('name')}"


def comment_on_object_sql(object_type: str, full_table_name: str, description: str) -> str:
    """Build a COMMENT ON TABLE/VIEW statement"""
    return f"COMMENT ON {object_type} {full_table_name} IS '{escape_comment_value(description)}';"


def comment_on_column_sql(full_table_name: str, column_name: str, description: str) -> str:
    """Build a COMMENT ON COLUMN statement"""
    return f"COMMENT ON COLUMN {full_table_name}.{column_name} IS '{escape_comment_value(description)}';"


def unset_object_comment_sql(object_type: str, full_table_name: str) -> str:
    """Build an UNSET COMMENT statement for a table or view"""
    return f"ALTER {object_type} {full_table_name} UNSET COMMENT;"


def unset_column_comment_sql(object_type: str, full_table_name: str, column_name: str) -> str:
    """Build an UNSET COMMENT statement for a column"""
    return f"ALTER {object_type} {full_table_name} ALTER COLUMN {column_name} UNSET COMMENT;"


def extract_descriptions(catalog_columns: Dict) -> Tuple[
    Dict[str, Tuple[str, str]],
    Dict[Tuple[str, str], Tuple[str, str]]
]:
    """
    Extract syncable descriptions from catalog data

    Args:
        catalog_columns: {table_id: {"table": {...}, "columns": [...]}}

    Returns:
        Tuple of (table_descriptions, column_descriptions)
        - table_descriptions: {full_table_name: (description, object_type)}
        - column_descriptions: {(full_table_name, column_name): (description, object_type)}
    """
    table_descriptions = {}
    column_descriptions = {}

    for table_data in (catalog_columns or {}).values():
        table_info = table_data.get("table", {}) or {}
        full_table_name = get_full_table_name(table_info)
        if not full_table_name:
            continue
        object_type = get_object_type(table_info)

        table_description = get_sync_description(table_info)
        if table_description:
            table_descriptions[full_table_name] = (table_description, object_type)

        for column in table_data.get("columns", []) or []:
            column_name = column.get("name", "")
            column_description = get_sync_description(column)
            if column_name and column_description:
                column_descriptions[(full_table_name, column_name)] = (column_description, object_type)

    return table_descriptions, column_descriptions


def generate_current_description_statements(catalog_columns: Dict) -> Tuple[List[str], Dict]:
    """
    Generate COMMENT statements for every current Catalog description

    Args:
        catalog_columns: Current catalog data

    Returns:
        Tuple of (list of SQL lines, stats dict)
    """
    table_descriptions, column_descriptions = extract_descriptions(catalog_columns)
    stats = {
        "table_descriptions": len(table_descriptions),
        "column_descriptions": len(column_descriptions),
    }

    if not table_descriptions and not column_descriptions:
        return [], stats

    lines = [
        "-- ============================================================",
        "-- DESCRIPTIONS (COMMENT statements)",
        f"-- Table/view descriptions: {len(table_descriptions)}",
        f"-- Column descriptions: {len(column_descriptions)}",
        "-- ============================================================",
        "",
    ]

    # Group column descriptions by table so each object's comments sit together
    columns_by_table: Dict[str, List[Tuple[str, str]]] = {}
    for (table, column), (description, _) in column_descriptions.items():
        columns_by_table.setdefault(table, []).append((column, description))

    for table in sorted(set(table_descriptions) | set(columns_by_table)):
        lines.append(f"-- Description: {table}")
        if table in table_descriptions:
            description, object_type = table_descriptions[table]
            lines.append(comment_on_object_sql(object_type, table, description))
        for column, description in sorted(columns_by_table.get(table, [])):
            lines.append(comment_on_column_sql(table, column, description))
        lines.append("")

    return lines, stats


# ============================================================
# TAGS
# ============================================================



def parse_tag_label(tag_label: str) -> Tuple[str, str]:
    """
    Parse tag label to extract key-value pair

    Args:
        tag_label: Tag label from catalog (e.g., "catalog:sensitive location")

    Returns:
        Tuple of (key, value) where key is uppercase and value preserves original case
    """
    if ":" in tag_label:
        # Split on first colon only to handle cases where value might contain colons
        parts = tag_label.split(":", 1)
        key = parts[0].strip().upper()
        value = parts[1].strip()
        return key, value
    else:
        # If no colon, use the whole label as both key and value
        clean_label = tag_label.strip()
        return clean_label.upper(), clean_label


def escape_sql_value(value: str) -> str:
    """
    Escape a string value for safe inclusion in Snowflake SQL.
    Replaces single quotes with doubled single quotes (Snowflake convention).

    Args:
        value: Raw string value

    Returns:
        Escaped string safe for SQL interpolation
    """
    if not value:
        return value
    return value.replace("'", "''")


def format_snowflake_identifier(name: str) -> str:
    """
    Format an identifier for Snowflake (uppercase and replace spaces with underscores)

    Args:
        name: Original name

    Returns:
        Formatted identifier suitable for Snowflake
    """
    return name.replace(" ", "_").replace("-", "_").upper()


def collect_all_tags(catalog_columns: Dict[str, Dict]) -> Set[Tuple[str, str]]:
    """
    Collect all unique tag key-value pairs from the catalog data

    Args:
        catalog_columns: Dictionary mapping table IDs to their table info and columns

    Returns:
        Set of unique (key, value) tuples
    """
    all_tags = set()

    for table_data in catalog_columns.values():
        # Table-level tags
        table_info = table_data.get("table", {})
        for tag_entity in table_info.get("tagEntities", []):
            tag_label = tag_entity.get("tag", {}).get("label", "")
            if tag_label:
                key, value = parse_tag_label(tag_label)
                all_tags.add((key, value))

        # Column-level tags
        for column in table_data.get("columns", []):
            for tag_entity in column.get("tagEntities", []):
                tag_label = tag_entity.get("tag", {}).get("label", "")
                if tag_label:
                    key, value = parse_tag_label(tag_label)
                    all_tags.add((key, value))

    return all_tags


def generate_create_tag_statements(all_tags: Set[Tuple[str, str]]) -> List[str]:
    """
    Generate CREATE TAG statements for all unique tag keys

    Args:
        all_tags: Set of unique (key, value) tuples

    Returns:
        List of CREATE TAG statements
    """
    statements = []

    # Group tags by key
    tag_keys = {}
    for key, value in all_tags:
        if key not in tag_keys:
            tag_keys[key] = []
        tag_keys[key].append(value)

    statements.append("-- ============================================================")
    statements.append("-- CREATE TAG statements")
    statements.append("-- These tags must exist in Snowflake before applying to objects")
    statements.append("-- ============================================================")
    statements.append("")

    for key in sorted(tag_keys.keys()):
        tag_name = format_snowflake_identifier(key)
        values = sorted(set(tag_keys[key]))

        statements.append(f"-- Tag: {tag_name}")
        statements.append(f"-- Values found in catalog: {', '.join(values)}")
        statements.append(f"CREATE TAG IF NOT EXISTS {tag_name}")
        statements.append(f"    COMMENT = 'Tag imported from catalog with key: {key}';")
        statements.append("")

    return statements


def format_timestamp_comment(timestamp_ms):
    """
    Convert millisecond timestamp to human-readable format for SQL comments

    Args:
        timestamp_ms: Timestamp in milliseconds since epoch

    Returns:
        Formatted string like "2026-02-08 15:16:34"
    """
    if not timestamp_ms:
        return ""

    try:
        # Convert milliseconds to seconds and create datetime
        dt = datetime.fromtimestamp(timestamp_ms / 1000)
        # Format as readable date/time
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OSError):
        # If conversion fails, return the original value
        return str(timestamp_ms)


def generate_alter_statements_for_table(table_info: Dict, columns: List[Dict]) -> List[str]:
    """
    Generate ALTER statements for a single table and its columns

    Args:
        table_info: Table metadata (including table-level tags)
        columns: List of columns with tags

    Returns:
        List of SQL statements
    """
    statements = []

    schema = table_info.get("schema", {})
    database = schema.get("database", {})
    full_table_path = f"{database.get('name')}.{schema.get('name')}.{table_info.get('name')}"

    # Get table updatedAt timestamp
    table_updated_at = table_info.get("updatedAt", "")

    # Add header comment
    statements.append(f"-- Table: {full_table_path}")

    # Check for table-level tags
    table_tags_added = False
    table_tag_entities = table_info.get("tagEntities", [])
    if table_tag_entities:
        statements.append(f"-- Table-level tags: {len(table_tag_entities)}")
        table_tags_added = True

        # Process table-level tags
        for tag_entity in table_tag_entities:
            tag = tag_entity.get("tag", {})
            tag_label = tag.get("label", "")
            # Get both timestamps from the TagEntity itself
            tag_entity_created_at = tag_entity.get("createdAt", "")
            tag_entity_updated_at = tag_entity.get("updatedAt", "")

            if tag_label:
                key, value = parse_tag_label(tag_label)
                tag_name = format_snowflake_identifier(key)

                # Add timestamp comment if available - showing both TagEntity timestamps
                created_readable = format_timestamp_comment(tag_entity_created_at)
                updated_readable = format_timestamp_comment(tag_entity_updated_at)

                if created_readable and updated_readable:
                    # If both timestamps are the same (tag never modified), show simplified format
                    if created_readable == updated_readable:
                        timestamp_comment = f"  -- Tag applied: {created_readable}"
                    else:
                        timestamp_comment = f"  -- Tag applied: {created_readable}, last updated: {updated_readable}"
                elif created_readable:
                    timestamp_comment = f"  -- Tag applied: {created_readable}"
                elif updated_readable:
                    timestamp_comment = f"  -- Tag updated: {updated_readable}"
                else:
                    timestamp_comment = ""

                statements.append("")
                statements.append(f"-- Apply table-level tag: {tag_label}")
                statements.append(f"ALTER TABLE {full_table_path}")
                statements.append(f"    SET TAG {tag_name} = '{escape_sql_value(value)}';{timestamp_comment}")

    # Process column tags if any
    if columns:
        if table_tags_added:
            statements.append("")
        statements.append(f"-- Column-level tags: {len(columns)} columns with tags")
        statements.append("")

        # Process each column individually with its tags
        for column in columns:
            column_name = column.get("name", "")
            tag_entities = column.get("tagEntities", [])

            # Collect all tags for this column with their individual timestamps
            column_tags = []
            for tag_entity in tag_entities:
                tag = tag_entity.get("tag", {})
                tag_label = tag.get("label", "")
                # Get both timestamps from the TagEntity itself
                tag_entity_created_at = tag_entity.get("createdAt", "")
                tag_entity_updated_at = tag_entity.get("updatedAt", "")

                if tag_label:
                    key, value = parse_tag_label(tag_label)
                    tag_name = format_snowflake_identifier(key)
                    column_tags.append((tag_name, value, tag_label, tag_entity_created_at, tag_entity_updated_at))

            # Generate ALTER statement for each tag on this column
            if column_tags:
                for tag_name, value, original_label, tag_entity_created_at, tag_entity_updated_at in column_tags:
                    # Add timestamp comment if available - showing both TagEntity timestamps
                    created_readable = format_timestamp_comment(tag_entity_created_at)
                    updated_readable = format_timestamp_comment(tag_entity_updated_at)

                    if created_readable and updated_readable:
                        # If both timestamps are the same (tag never modified), show simplified format
                        if created_readable == updated_readable:
                            timestamp_comment = f"  -- Tag applied: {created_readable}"
                        else:
                            timestamp_comment = f"  -- Tag applied: {created_readable}, last updated: {updated_readable}"
                    elif created_readable:
                        timestamp_comment = f"  -- Tag applied: {created_readable}"
                    elif updated_readable:
                        timestamp_comment = f"  -- Tag updated: {updated_readable}"
                    else:
                        timestamp_comment = ""

                    statements.append(f"-- Column {column_name}: {original_label}")
                    statements.append(f"ALTER TABLE {full_table_path}")
                    statements.append(f"    ALTER COLUMN {column_name}")
                    statements.append(f"        SET TAG {tag_name} = '{escape_sql_value(value)}';{timestamp_comment}")
                statements.append("")
    elif not table_tags_added:
        # No tags at all
        return []

    return statements


def generate_all_sql_statements(catalog_columns: Dict[str, Dict]) -> List[str]:
    """
    Generate ALTER statements for all tables with tagged columns or table tags

    Args:
        catalog_columns: Dictionary mapping table IDs to their table info and columns

    Returns:
        List of all SQL statements
    """
    all_statements = []

    # First collect all unique tags
    all_tags = collect_all_tags(catalog_columns)

    # Generate CREATE TAG statements
    create_statements = generate_create_tag_statements(all_tags)
    all_statements.extend(create_statements)

    # Add separator
    all_statements.append("")
    all_statements.append("-- ============================================================")
    all_statements.append("-- ALTER TABLE statements to apply tags")
    all_statements.append("-- ============================================================")
    all_statements.append("")

    # Generate ALTER statements for each table
    for table_id, table_data in catalog_columns.items():
        table_info = table_data.get("table", {})
        columns = table_data.get("columns", [])

        # Only columns with tags get tag statements (some columns are kept for descriptions only)
        tagged_columns = [c for c in columns if c.get("tagEntities")]

        statements = generate_alter_statements_for_table(table_info, tagged_columns)
        if statements:
            all_statements.extend(statements)
            all_statements.append("")  # Add blank line between tables

    # Generate COMMENT statements for descriptions
    description_statements, description_stats = generate_current_description_statements(catalog_columns)
    if description_statements:
        all_statements.append("")
        all_statements.extend(description_statements)

    # Count non-comment, non-empty statements
    sql_count = len([s for s in all_statements if s.strip() and not s.startswith('--')])
    logger.info(f"Generated {sql_count} SQL statements for {len(catalog_columns)} table(s)")
    logger.info(f"Found {len(all_tags)} unique tag key-value pairs")
    logger.info(
        f"Found {description_stats['table_descriptions']} table and "
        f"{description_stats['column_descriptions']} column descriptions to sync"
    )

    return all_statements


def create_sql_file_content(statements: List[str], catalog_columns: Dict[str, Dict]) -> str:
    """
    Create complete SQL file content with header and footer

    Args:
        statements: List of SQL statements
        catalog_columns: Dictionary with table and column data

    Returns:
        Complete SQL file content as string
    """
    # Collect all unique tags for summary
    all_tags = collect_all_tags(catalog_columns)

    # Group tags by key for summary
    tag_keys = {}
    for key, value in all_tags:
        if key not in tag_keys:
            tag_keys[key] = set()
        tag_keys[key].add(value)

    # Build header
    header = [
        "-- ============================================================",
        "-- Snowflake TAG and DESCRIPTION Management Script",
        "-- Generated from Catalog Metadata",
        f"-- Generated: {datetime.now().isoformat()}",
        f"-- Tables processed: {len(catalog_columns)}",
        "-- ============================================================",
        "",
        "-- This script will:",
        "-- 1. Create all necessary tags in Snowflake",
        "-- 2. Apply tags to tables and columns based on catalog metadata",
        "-- 3. Apply Catalog descriptions as table, view and column comments",
        "",
        "-- IMPORTANT: Review and run this script in the appropriate Snowflake context",
        "-- You may need to set your database and schema context:",
        "-- USE DATABASE your_database;",
        "-- USE SCHEMA your_schema;",
        "",
        "-- ============================================================",
        ""
    ]

    # Build footer with summary
    footer = [
        "",
        "-- ============================================================",
        "-- Summary:",
        f"--   Tables processed: {len(catalog_columns)}",
        f"--   Unique tag keys: {len(tag_keys)}",
    ]

    # Add details about each tag key
    for key in sorted(tag_keys.keys()):
        values = sorted(tag_keys[key])
        footer.append(f"--   Tag '{key}': {len(values)} unique values")
        if len(values) <= 5:
            footer.append(f"--     Values: {', '.join(values)}")
        else:
            footer.append(f"--     Sample values: {', '.join(values[:3])}, ... ({len(values)} total)")

    footer.append(f"--   Total tag assignments: {sum(1 for _ in all_tags)}")
    footer.append("-- ============================================================")
    footer.append("-- End of script")

    # Combine all parts
    full_content = header + statements + footer

    return "\n".join(full_content)
