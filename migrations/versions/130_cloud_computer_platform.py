"""Persist the managed OS selection and verified Windows desktops on SSH-paired WSL2."""

from alembic import op

revision = "130"
down_revision = "129"
branch_labels = None
depends_on = None


def _replace_generated_column(expression: str) -> None:
    # PostgreSQL 16 cannot replace a stored generation expression in place.
    # Its inputs stay in provider_config across both upgrade and downgrade.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE computers DROP COLUMN os_platform")
    op.execute(f"""
        ALTER TABLE computers ADD COLUMN os_platform varchar(16)
        GENERATED ALWAYS AS ({expression}) STORED
    """)


def upgrade() -> None:
    _replace_generated_column("""
        CASE WHEN kind = 'ssh' AND provider_config @> '{"os": "Linux", "wsl_rdp": true}'
                  AND NOT (provider_config @> '{"helper": true}') THEN 'windows'
             WHEN kind = 'ssh' THEN CASE provider_config->>'os'
                WHEN 'Darwin' THEN 'macos' WHEN 'Linux' THEN 'linux' END
             WHEN kind = 'daytona' THEN COALESCE(provider_config->>'os_platform', 'linux')
             ELSE 'linux' END
    """)
    op.execute("""
        ALTER TABLE computers ADD CONSTRAINT computers_os_platform_valid
        CHECK (os_platform IN ('linux', 'macos', 'windows'))
    """)
    # A deployment can list many VMs on a reservation. Each VM belongs to
    # exactly one dsalpha computer, including across concurrent user creates.
    op.execute("""
        CREATE UNIQUE INDEX computers_reserved_mac_sandbox
        ON computers ((provider_config->>'macos_sandbox_id'))
        WHERE kind = 'daytona' AND os_platform = 'macos'
    """)
    _desktop_transports(include_rdp=True)


def downgrade() -> None:
    # Revision 129 would report these as Linux and reconnect them using the
    # Linux provider. Keep the rows intact until the operator retires them.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM computers WHERE kind = 'daytona'
                       AND os_platform IN ('macos', 'windows') AND status <> 'deleted') THEN
                RAISE EXCEPTION 'Retire managed macOS and Windows computers before downgrading to 129';
            END IF;
        END $$
    """)
    op.execute("DROP INDEX computers_reserved_mac_sandbox")
    _desktop_transports(include_rdp=False)
    _replace_generated_column("""
        CASE WHEN kind = 'ssh' THEN CASE provider_config->>'os'
                WHEN 'Darwin' THEN 'macos' WHEN 'Linux' THEN 'linux' END
             ELSE 'linux' END
    """)


def _desktop_transports(*, include_rdp: bool) -> None:
    values = "'novnc', 'vnc-ws', 'screenshot'"
    if include_rdp:
        values += ", 'rdp-ssh'"
    else:
        op.execute("UPDATE computers SET desktop_state = 'off', desktop_transport = NULL WHERE desktop_transport = 'rdp-ssh'")
        op.execute("""
            UPDATE computer_desktop_sessions SET ended_at = now(), end_reason = 'downgrade'
             WHERE transport = 'rdp-ssh' AND ended_at IS NULL
        """)
    for table, column in (("computers", "desktop_transport"), ("computer_desktop_sessions", "transport")):
        name = f"{table}_{column}_check"
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
        # A rollback keeps historical RDP sessions readable while enforcing
        # the old constraint on subsequent writes. Never rewrite their audit.
        preserve_history = not include_rdp and table == "computer_desktop_sessions"
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({column} IN ({values}))"
                   + (" NOT VALID" if preserve_history else ""))
