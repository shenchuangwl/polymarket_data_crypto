-- pmresearch DuckDB schema (read-only research). All timestamps are UTC.
-- Raw collected rows are also kept as partitioned parquet under data/parquet/<table>/source=<src>/date=<YYYY-MM-DD>/.
-- Every collected row carries fetched_at_utc + raw_ref (archive file) for provenance.

CREATE TABLE IF NOT EXISTS markets (
    condition_id        VARCHAR PRIMARY KEY,
    market_id           VARCHAR,
    slug                VARCHAR,
    question            VARCHAR,
    event_id            VARCHAR,
    event_slug          VARCHAR,
    tags                VARCHAR,          -- JSON array of tag slugs/labels
    outcomes            VARCHAR,          -- JSON array
    token_ids           VARCHAR,          -- JSON array, same order as outcomes
    outcome_prices      VARCHAR,          -- JSON array at fetch time
    neg_risk            BOOLEAN,
    start_date          TIMESTAMP,
    end_date            TIMESTAMP,
    closed_time         TIMESTAMP,
    closed              BOOLEAN,
    active              BOOLEAN,
    volume              DOUBLE,
    liquidity           DOUBLE,
    fees_enabled        BOOLEAN,
    fee_rate            DOUBLE,
    fee_exponent        DOUBLE,
    fee_taker_only      BOOLEAN,
    fee_rebate_rate     DOUBLE,
    resolution_status   VARCHAR,
    winning_outcome_index INTEGER,        -- derived from final outcome prices (1/0); NULL if unresolved
    is_crypto           BOOLEAN,
    crypto_asset        VARCHAR,
    is_updown           BOOLEAN,
    cadence             VARCHAR,
    cadence_minutes     INTEGER,
    source              VARCHAR,
    fetched_at_utc      TIMESTAMP,
    raw_ref             VARCHAR
);
-- added in 0.2.0; ALTER keeps databases created by 0.1.x working (columns are filled on the next markets pull)
ALTER TABLE markets ADD COLUMN IF NOT EXISTS series_slug VARCHAR;
ALTER TABLE markets ADD COLUMN IF NOT EXISTS series_recurrence VARCHAR;   -- raw Gamma series recurrence
ALTER TABLE markets ADD COLUMN IF NOT EXISTS cadence_source VARCHAR;      -- series | text

CREATE TABLE IF NOT EXISTS tokens (
    token_id        VARCHAR PRIMARY KEY,
    condition_id    VARCHAR,
    outcome         VARCHAR,
    outcome_index   INTEGER,
    is_winner       BOOLEAN,
    source          VARCHAR,
    fetched_at_utc  TIMESTAMP
);

CREATE TABLE IF NOT EXISTS trades (
    trade_uid       VARCHAR PRIMARY KEY,  -- sha1 of identifying fields (API gives no fill id)
    wallet          VARCHAR,
    side            VARCHAR,              -- BUY | SELL (from wallet's perspective)
    token_id        VARCHAR,
    condition_id    VARCHAR,
    outcome         VARCHAR,
    outcome_index   INTEGER,
    size            DOUBLE,               -- shares
    price           DOUBLE,
    usdc_value      DOUBLE,               -- size * price
    fee_usdc        DOUBLE,               -- NULL when the source does not report fees
    role            VARCHAR,              -- maker | taker | unknown
    ts              TIMESTAMP,
    ts_unix         BIGINT,
    title           VARCHAR,
    slug            VARCHAR,
    event_slug      VARCHAR,
    tx_hash         VARCHAR,
    source          VARCHAR,              -- data_v2 | data_v1 | chain_v1 | chain_v2 ...
    fetched_at_utc  TIMESTAMP,
    raw_ref         VARCHAR
);

CREATE TABLE IF NOT EXISTS activity (
    activity_uid    VARCHAR PRIMARY KEY,
    wallet          VARCHAR,
    type            VARCHAR,              -- TRADE SPLIT MERGE REDEEM REWARD CONVERSION MIGRATION DEPOSIT WITHDRAWAL YIELD
                                          -- MAKER_REBATE TAKER_REBATE REFERRAL_REWARD TIP DIRECTIONAL_* THRESHOLD_* TRANSFER_IN/OUT
    side            VARCHAR,
    token_id        VARCHAR,
    condition_id    VARCHAR,
    outcome         VARCHAR,
    outcome_index   INTEGER,
    size            DOUBLE,
    usdc_size       DOUBLE,
    price           DOUBLE,
    ts              TIMESTAMP,
    ts_unix         BIGINT,
    title           VARCHAR,
    slug            VARCHAR,
    event_slug      VARCHAR,
    tx_hash         VARCHAR,
    source          VARCHAR,
    fetched_at_utc  TIMESTAMP,
    raw_ref         VARCHAR,
    fee_usdc        DOUBLE                -- only if the API returns a fee field (UNVERIFIED alias fee_usdc / fee)
);
ALTER TABLE activity ADD COLUMN IF NOT EXISTS fee_usdc DOUBLE;

CREATE TABLE IF NOT EXISTS positions (
    wallet           VARCHAR,
    token_id         VARCHAR,
    condition_id     VARCHAR,
    status           VARCHAR,
    current_size     DOUBLE,
    avg_price        DOUBLE,
    entry_cost_usdc  DOUBLE,
    entry_fees_usdc  DOUBLE,
    total_cost_usdc  DOUBLE,
    current_price    DOUBLE,
    current_value    DOUBLE,
    realized_pnl     DOUBLE,
    unrealized_pnl   DOUBLE,
    total_pnl        DOUBLE,
    redeemable       BOOLEAN,
    mergeable        BOOLEAN,
    negative_risk    BOOLEAN,
    outcome          VARCHAR,
    outcome_index    INTEGER,
    opposite_token_id VARCHAR,
    end_date         VARCHAR,
    last_event_at    TIMESTAMP,
    title            VARCHAR,
    slug             VARCHAR,
    event_slug       VARCHAR,
    source           VARCHAR,
    snapshot_at_utc  TIMESTAMP,
    raw_ref          VARCHAR,
    PRIMARY KEY (wallet, token_id, status, snapshot_at_utc)
);

CREATE TABLE IF NOT EXISTS closed_positions (
    wallet           VARCHAR,
    token_id         VARCHAR,
    condition_id     VARCHAR,
    status           VARCHAR,
    current_size     DOUBLE,
    avg_price        DOUBLE,
    entry_cost_usdc  DOUBLE,
    entry_fees_usdc  DOUBLE,
    total_cost_usdc  DOUBLE,
    current_price    DOUBLE,
    current_value    DOUBLE,
    realized_pnl     DOUBLE,
    unrealized_pnl   DOUBLE,
    total_pnl        DOUBLE,
    redeemable       BOOLEAN,
    mergeable        BOOLEAN,
    negative_risk    BOOLEAN,
    outcome          VARCHAR,
    outcome_index    INTEGER,
    opposite_token_id VARCHAR,
    end_date         VARCHAR,
    last_event_at    TIMESTAMP,
    title            VARCHAR,
    slug             VARCHAR,
    event_slug       VARCHAR,
    source           VARCHAR,
    snapshot_at_utc  TIMESTAMP,
    raw_ref          VARCHAR,
    PRIMARY KEY (wallet, token_id, snapshot_at_utc)
);

CREATE TABLE IF NOT EXISTS price_history (
    token_id        VARCHAR,
    ts              TIMESTAMP,
    ts_unix         BIGINT,
    price           DOUBLE,
    resolution_seconds INTEGER,
    source          VARCHAR,
    fetched_at_utc  TIMESTAMP,
    PRIMARY KEY (token_id, ts_unix, source)
);

-- One row per websocket event (book snapshot, level change, last trade, best bid/ask ...).
CREATE TABLE IF NOT EXISTS orderbook_snapshots (
    recv_ts_utc     TIMESTAMP,            -- local receive time (time.time_ns)
    recv_ns         BIGINT,
    exchange_ts_ms  BIGINT,
    event_type      VARCHAR,              -- book | price_change | last_trade_price | tick_size_change | best_bid_ask | ...
    asset_id        VARCHAR,
    condition_id    VARCHAR,
    side            VARCHAR,
    price           DOUBLE,
    size            DOUBLE,
    best_bid        DOUBLE,
    best_ask        DOUBLE,
    bids_json       VARCHAR,              -- full levels for 'book' events
    asks_json       VARCHAR,
    epoch           VARCHAR,              -- book update stream id (py-sdk OrderBookSequence)
    seq             BIGINT,
    seq_gap         BOOLEAN,
    source          VARCHAR
);

CREATE TABLE IF NOT EXISTS wallets (
    wallet          VARCHAR PRIMARY KEY,
    discovered_via  VARCHAR,
    discovered_at_utc TIMESTAMP,
    name            VARCHAR,
    leaderboard_pnl DOUBLE,
    leaderboard_volume DOUBLE,
    leaderboard_window VARCHAR,
    leaderboard_rank INTEGER,
    excluded        BOOLEAN DEFAULT FALSE,
    excluded_reason VARCHAR
);

CREATE TABLE IF NOT EXISTS wallet_metrics (
    wallet                VARCHAR,
    window_name           VARCHAR,
    window_start_utc      TIMESTAMP,
    as_of_utc             TIMESTAMP,
    trade_count           BIGINT,
    buy_count             BIGINT,
    sell_count            BIGINT,
    volume_usdc           DOUBLE,
    realized_pnl          DOUBLE,
    settlement_pnl        DOUBLE,
    income_usdc           DOUBLE,
    fees_usdc             DOUBLE,
    unrealized_pnl        DOUBLE,
    total_pnl             DOUBLE,
    capital_deployed      DOUBLE,
    roi                   DOUBLE,
    win_rate_market       DOUBLE,
    win_rate_position     DOUBLE,
    profit_factor         DOUBLE,
    avg_win               DOUBLE,
    avg_loss              DOUBLE,
    sharpe_daily          DOUBLE,
    sortino_daily         DOUBLE,
    max_drawdown          DOUBLE,
    max_drawdown_frac     DOUBLE,
    dominance             DOUBLE,
    hhi                   DOUBLE,
    active_days           BIGINT,
    history_days          DOUBLE,
    hold_hours_p25        DOUBLE,
    hold_hours_median     DOUBLE,
    hold_hours_p75        DOUBLE,
    maker_ratio           DOUBLE,
    crypto_updown_share   DOUBLE,
    bilateral_ratio       DOUBLE,
    timing_ratio          DOUBLE,
    late_ratio            DOUBLE,
    hold_to_resolution_ratio DOUBLE,
    price_band_shares     VARCHAR,        -- JSON {band: share of buy volume}
    avg_entry_price       DOUBLE,
    consistency_weekly    DOUBLE,
    median_intertrade_s   DOUBLE,
    markets_traded        BIGINT,
    computed_at_utc       TIMESTAMP,
    PRIMARY KEY (wallet, window_name, as_of_utc)
);
-- share of traded volume in Crypto markets (of the volume whose market is stored) and the share that is classified
ALTER TABLE wallet_metrics ADD COLUMN IF NOT EXISTS crypto_share DOUBLE;
ALTER TABLE wallet_metrics ADD COLUMN IF NOT EXISTS crypto_share_known DOUBLE;

CREATE TABLE IF NOT EXISTS wallet_scores (
    wallet           VARCHAR,
    window_name      VARCHAR,
    preset           VARCHAR,
    score            DOUBLE,
    passed_filters   BOOLEAN,
    filter_reasons   VARCHAR,            -- JSON list of human-readable reasons
    bonus_points     DOUBLE,
    components_json  VARCHAR,            -- JSON list of {component, metric, raw, normalized, weight, contribution}
    computed_at_utc  TIMESTAMP,
    PRIMARY KEY (wallet, window_name, preset, computed_at_utc)
);

-- Long-form component table: contributions sum to wallet_scores.score - bonus_points.
CREATE TABLE IF NOT EXISTS wallet_score_components (
    wallet           VARCHAR,
    window_name      VARCHAR,
    preset           VARCHAR,
    component        VARCHAR,
    metric           VARCHAR,
    raw_value        DOUBLE,
    normalized_value DOUBLE,
    weight           DOUBLE,
    contribution     DOUBLE,
    note             VARCHAR,
    computed_at_utc  TIMESTAMP
);

CREATE TABLE IF NOT EXISTS strategy_labels (
    wallet          VARCHAR,
    window_name     VARCHAR,
    label_id        INTEGER,
    label           VARCHAR,
    confidence      DOUBLE,
    claim_type      VARCHAR CHECK (claim_type IN ('fact', 'inference', 'hypothesis')),
    evidence_ref    VARCHAR,             -- JSON: features used, their values, thresholds, missing inputs
    computed_at_utc TIMESTAMP
);

CREATE TABLE IF NOT EXISTS pnl_ledger (
    wallet          VARCHAR,
    ts              TIMESTAMP,
    ts_unix         BIGINT,
    ref_uid         VARCHAR,
    kind            VARCHAR,             -- TRADE_BUY TRADE_SELL SPLIT MERGE REDEEM SETTLEMENT DEPOSIT WITHDRAWAL TRANSFER_IN ...
    category        VARCHAR,             -- trading | settlement | external | income | fee | unmodeled
    condition_id    VARCHAR,
    token_id        VARCHAR,
    qty_delta       DOUBLE,
    cash_flow_usdc  DOUBLE,
    realized_fifo   DOUBLE,
    realized_avg    DOUBLE,
    note            VARCHAR
);

CREATE TABLE IF NOT EXISTS pnl_reconciliation (
    wallet          VARCHAR,
    computed_field  VARCHAR,
    computed_value  DOUBLE,
    api_field       VARCHAR,
    api_value       DOUBLE,
    diff            DOUBLE,
    within_tolerance BOOLEAN,
    computed_at_utc TIMESTAMP
);
-- whether the local history can be compared with the API value at all (see pnl.reconcile), and why
ALTER TABLE pnl_reconciliation ADD COLUMN IF NOT EXISTS comparable BOOLEAN;
ALTER TABLE pnl_reconciliation ADD COLUMN IF NOT EXISTS scope_note VARCHAR;

CREATE TABLE IF NOT EXISTS cleaning_log (
    table_name      VARCHAR,
    row_uid         VARCHAR,
    wallet          VARCHAR,
    rule            VARCHAR,
    action          VARCHAR,             -- drop | flag
    detail          VARCHAR,
    logged_at_utc   TIMESTAMP
);

CREATE TABLE IF NOT EXISTS binance_klines (
    symbol          VARCHAR,
    market          VARCHAR,             -- spot | usdm
    interval        VARCHAR,
    open_time_ms    BIGINT,
    open            DOUBLE,
    high            DOUBLE,
    low             DOUBLE,
    close           DOUBLE,
    volume          DOUBLE,
    close_time_ms   BIGINT,
    quote_volume    DOUBLE,
    n_trades        BIGINT,
    source          VARCHAR,
    fetched_at_utc  TIMESTAMP,
    PRIMARY KEY (symbol, market, interval, open_time_ms)
);

CREATE TABLE IF NOT EXISTS chain_logs (
    block_number    BIGINT,
    tx_hash         VARCHAR,
    log_index       BIGINT,
    address         VARCHAR,
    event_name      VARCHAR,
    topic0          VARCHAR,
    decoded_json    VARCHAR,
    source          VARCHAR,
    fetched_at_utc  TIMESTAMP,
    block_ts_unix   BIGINT,              -- block timestamp when known (log field blockTimestamp or eth_getBlockByNumber)
    PRIMARY KEY (tx_hash, log_index)
);
ALTER TABLE chain_logs ADD COLUMN IF NOT EXISTS block_ts_unix BIGINT;

CREATE TABLE IF NOT EXISTS backtest_runs (
    run_id          VARCHAR PRIMARY KEY,
    strategy        VARCHAR,
    scenario        VARCHAR,
    split           VARCHAR,
    params_json     VARCHAR,
    metrics_json    VARCHAR,
    started_at_utc  TIMESTAMP
);

-- Provenance + resume state. One row per fetched page; final row per run has status 'complete'.
CREATE TABLE IF NOT EXISTS fetch_log (
    source          VARCHAR,             -- gamma | data | clob | binance | rpc | blockscout
    endpoint        VARCHAR,
    params_hash     VARCHAR,
    params_json     VARCHAR,
    page            INTEGER,
    cursor          VARCHAR,             -- cursor/offset used to fetch the NEXT page ('' when done)
    rows            INTEGER,
    status          VARCHAR,             -- page | complete | capped | error | skipped ; run rows: run_start | run_complete | run_capped
    http_status     INTEGER,
    error           VARCHAR,
    archive_path    VARCHAR,
    fetched_at_utc  TIMESTAMP,
    row_kind        VARCHAR,             -- page (one row per page / final status) | run (one row per windowed run)
    job_key         VARCHAR,             -- stable job identity: endpoint + stable params + since spec (no clock values)
    window_start    BIGINT,              -- resolved absolute window start of the run (unix s, or block for chain)
    window_end      BIGINT,              -- resolved absolute window end (NULL = open)
    covered_from    BIGINT,              -- oldest timestamp/block actually covered by the fetched pages
    covered_to      BIGINT,              -- newest timestamp/block actually covered
    truncated       BOOLEAN,             -- TRUE when a page cap stopped the run before the window was exhausted
    range_unit      VARCHAR,             -- s | block
    snapshot_id     VARCHAR              -- snapshot-type endpoints: dated snapshot partition (e.g. 2026-12-16)
);
-- Older databases: add the incremental-refresh columns in place (no-op when present).
ALTER TABLE fetch_log ADD COLUMN IF NOT EXISTS row_kind VARCHAR;
ALTER TABLE fetch_log ADD COLUMN IF NOT EXISTS job_key VARCHAR;
ALTER TABLE fetch_log ADD COLUMN IF NOT EXISTS window_start BIGINT;
ALTER TABLE fetch_log ADD COLUMN IF NOT EXISTS window_end BIGINT;
ALTER TABLE fetch_log ADD COLUMN IF NOT EXISTS covered_from BIGINT;
ALTER TABLE fetch_log ADD COLUMN IF NOT EXISTS covered_to BIGINT;
ALTER TABLE fetch_log ADD COLUMN IF NOT EXISTS truncated BOOLEAN;
ALTER TABLE fetch_log ADD COLUMN IF NOT EXISTS range_unit VARCHAR;
ALTER TABLE fetch_log ADD COLUMN IF NOT EXISTS snapshot_id VARCHAR;

-- Snapshot-type endpoints: re-fetched every run into a dated snapshot (snapshot_date = UTC day of the run).
CREATE TABLE IF NOT EXISTS leaderboard_snapshots (
    snapshot_date   VARCHAR,
    window_name     VARCHAR,
    category        VARCHAR,
    sort_by         VARCHAR,
    rank            INTEGER,
    wallet          VARCHAR,
    pnl             DOUBLE,
    volume          DOUBLE,
    name            VARCHAR,
    fetched_at_utc  TIMESTAMP,
    raw_ref         VARCHAR,
    PRIMARY KEY (snapshot_date, window_name, category, sort_by, wallet)
);

CREATE TABLE IF NOT EXISTS biggest_winners (
    snapshot_date   VARCHAR,
    window_name     VARCHAR,
    category        VARCHAR,
    wallet          VARCHAR,
    pnl             DOUBLE,
    condition_id    VARCHAR,
    event_slug      VARCHAR,
    resolved_at     TIMESTAMP,
    kind            VARCHAR,
    fetched_at_utc  TIMESTAMP,
    raw_ref         VARCHAR
);

CREATE TABLE IF NOT EXISTS holders_snapshots (
    snapshot_date   VARCHAR,
    condition_id    VARCHAR,
    token_id        VARCHAR,
    wallet          VARCHAR,
    amount          DOUBLE,
    outcome_index   INTEGER,
    total_pnl       DOUBLE,
    fetched_at_utc  TIMESTAMP,
    raw_ref         VARCHAR,
    PRIMARY KEY (snapshot_date, token_id, wallet)
);

-- /v2/user-pnl points (cumulative series; py-sdk models/data/portfolio.py UserPnlPoint).
CREATE TABLE IF NOT EXISTS user_pnl_points (
    snapshot_date   VARCHAR,
    wallet          VARCHAR,
    interval        VARCHAR,
    fidelity        VARCHAR,
    ts              TIMESTAMP,
    ts_unix         BIGINT,
    realized_pnl    DOUBLE,
    unrealized_pnl  DOUBLE,
    economic_pnl    DOUBLE,
    fees            DOUBLE,
    fees_paid       DOUBLE,
    fees_refunded   DOUBLE,
    maker_rebate    DOUBLE,
    taker_rebate    DOUBLE,
    volume_usdc     DOUBLE,
    trade_count     BIGINT,
    point_json      VARCHAR,             -- full point as returned (all fields kept)
    fetched_at_utc  TIMESTAMP,
    raw_ref         VARCHAR,
    PRIMARY KEY (snapshot_date, wallet, interval, fidelity, ts_unix)
);

-- Append-type: wallet token transfers from Blockscout (newest-first pages; resumed with an overlap window).
CREATE TABLE IF NOT EXISTS wallet_transfers (
    wallet          VARCHAR,
    tx_hash         VARCHAR,
    log_index       BIGINT,
    ts              TIMESTAMP,
    ts_unix         BIGINT,
    token_address   VARCHAR,
    token_symbol    VARCHAR,
    token_type      VARCHAR,
    token_id        VARCHAR,
    from_addr       VARCHAR,
    to_addr         VARCHAR,
    direction       VARCHAR,             -- in | out | other (relative to wallet)
    amount          DOUBLE,
    source          VARCHAR,
    fetched_at_utc  TIMESTAMP,
    PRIMARY KEY (wallet, tx_hash, log_index, token_id)
);

-- Files written by `record-books` (Parquet only) that `merge-books` has loaded into orderbook_snapshots.
CREATE TABLE IF NOT EXISTS book_files_merged (
    file_name       VARCHAR PRIMARY KEY,
    rows            BIGINT,
    merged_at_utc   TIMESTAMP
);
