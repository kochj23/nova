-- Folding@home on the Nova cluster (2026-12-01). nova_folding.py writes these; the hub's /folding reads them.
CREATE TABLE IF NOT EXISTS folding_nodes (
    node            text PRIMARY KEY,           -- fleet name: nova-core8, nova-core3, office-2 ...
    hub_node        text,                       -- minion_nodes.node the Nova Cluster app shows (mac-studio for nova-core8)
    os              text,                       -- macos | linux
    method          text,                       -- launchd-user-agent | systemd | pending
    client_version  text,
    install_path    text,
    data_dir        text,
    cpus_cap        int,
    gpu_enabled     boolean NOT NULL DEFAULT false,
    policy          jsonb NOT NULL DEFAULT '{}'::jsonb,
    installed_at    timestamptz,
    blocker         text,                       -- why it is not installed / not folding, NULL when fine
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS folding_samples (
    id            bigserial PRIMARY KEY,
    ts            timestamptz NOT NULL DEFAULT now(),
    node          text NOT NULL,
    reachable     boolean NOT NULL,
    client_up     boolean NOT NULL DEFAULT false,
    state         text NOT NULL,                -- folding | ready | paused | offline | not_installed | blocked
    code          text NOT NULL DEFAULT '',     -- identity | night | gpu_busy | winrec | build | llm | memory | load | user_active | hold | offline
    reason        text,
    paused        boolean,
    units         int,
    unit_id       text,
    project       int,
    progress      real,                         -- 0..1 of the current work unit
    ppd           int,                          -- points per day estimate (client)
    eta           text,
    cpus          int,                          -- cpus configured for folding
    gpus          int,
    cpu_load      real,                         -- 1-min load / ncpu
    gpu_util      real,                         -- percent
    mem_free_pct  real,
    fah_user      text,
    fah_team      int,
    passkey_set   boolean,
    detail        jsonb NOT NULL DEFAULT '{}'::jsonb   -- never contains the passkey
);
CREATE INDEX IF NOT EXISTS folding_samples_node_ts ON folding_samples (node, ts DESC);
CREATE INDEX IF NOT EXISTS folding_samples_ts ON folding_samples (ts);

CREATE TABLE IF NOT EXISTS folding_stats (
    day         date NOT NULL,
    kind        text NOT NULL,                  -- donor | team
    name        text,
    team_id     int,
    score       bigint,
    wus         bigint,
    rank        int,
    raw         jsonb NOT NULL DEFAULT '{}'::jsonb,
    fetched_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (day, kind)
);

-- Latest sample per node.
CREATE OR REPLACE VIEW folding_latest AS
SELECT DISTINCT ON (node) * FROM folding_samples ORDER BY node, ts DESC;
