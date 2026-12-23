#!/bin/sh
set -eu

# Run as root on the VM (Azure RunShellScript is already elevated), or use sudo.
# Edit two lines below, replacing everything after the "=" (including the ${...}):
#   EXPECTED_SITE='https://crm.example.org'   your URL; run once like this (dry run)
#   APPLY=1                                   then run again to apply
APPLY=${APPLY:-0}
EXPECTED_SITE=${EXPECTED_SITE:-}
ESPO_CONTAINER=${ESPO_CONTAINER:-}
ESPO_ROOT=${ESPO_ROOT:-}
ESPO_USER=${ESPO_USER:-}
TIMEOUT_SECONDS=${TIMEOUT_SECONDS:-230}
ENABLE_APP_LOG=${ENABLE_APP_LOG:-1}

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

case "$APPLY:$ENABLE_APP_LOG" in
    0:0|0:1|1:0|1:1) ;;
    *) fail 'APPLY and ENABLE_APP_LOG must be 0 or 1.' ;;
esac
case "$EXPECTED_SITE" in
    http://?*|https://?*) ;;
    *) fail 'Set EXPECTED_SITE to the EspoCRM site URL (http:// or https://).'
esac

# No explicit target means the official installer layout.
if [ -z "$ESPO_CONTAINER" ] && [ -z "$ESPO_ROOT" ]; then
    ESPO_CONTAINER=espocrm
    ESPO_WORKER=${ESPO_WORKER-espocrm-daemon}
fi
ESPO_WORKER=${ESPO_WORKER:-}

if [ -n "$ESPO_CONTAINER" ]; then
    root=${ESPO_ROOT:-/var/www/html}
    espo_user=${ESPO_USER:-www-data}
else
    [ -z "$ESPO_WORKER" ] || fail 'ESPO_WORKER is only supported in Docker mode.'
    root=$ESPO_ROOT
fi
case "$root" in
    /*) ;;
    *) fail 'ESPO_ROOT must be an absolute path.' ;;
esac
if [ -z "$ESPO_CONTAINER" ]; then
    espo_user=${ESPO_USER:-$(stat -c '%U' -- "$root/data/config.php")}
    [ "$espo_user" != root ] || fail 'Set ESPO_USER to the non-root EspoCRM web-server user.'
fi

if [ -n "$ESPO_WORKER" ]; then
    worker_running=$(docker inspect --format '{{.State.Running}}' "$ESPO_WORKER") \
        || fail "Could not inspect worker container $ESPO_WORKER."
    [ "$worker_running" = true ] || fail "Worker container $ESPO_WORKER is not running."
    printf 'Worker container %s is running.\n' "$ESPO_WORKER"
    web_data=$(docker exec --user "$espo_user" --workdir "$root" "$ESPO_CONTAINER" stat -c '%d:%i' data)
    worker_data=$(docker exec --user "$espo_user" --workdir "$root" "$ESPO_WORKER" stat -c '%d:%i' data)
    [ "$web_data" = "$worker_data" ] || fail 'The selected containers do not share the EspoCRM data directory.'
else
    printf 'Worker status not checked; confirm a daemon or cron is running.\n'
fi

run_php() {
    if [ -n "$1" ]; then
        docker exec -i --user "$espo_user" --workdir "$root" \
            -e "ESPO_MODE=$2" -e "ESPO_SITE=$EXPECTED_SITE" \
            -e "ESPO_TIMEOUT=$TIMEOUT_SECONDS" -e "ESPO_APP_LOG=$ENABLE_APP_LOG" "$1" php
    else
        (
            cd "$root"
            if [ "$(id -un)" = "$espo_user" ]; then
                set -- php
            else
                set -- runuser -u "$espo_user" -- php
            fi
            "$@"
        )
    fi
}

run_espo() {
    printf '=== %s (%s) ===\n' "${1:-$root}" "$2"
    ESPO_MODE=$2 ESPO_SITE=$EXPECTED_SITE ESPO_TIMEOUT=$TIMEOUT_SECONDS ESPO_APP_LOG=$ENABLE_APP_LOG \
        run_php "$1" "$2" <<'PHP'
<?php
function readConfig(string $path): array
{
    if (!is_file($path)) {
        return [];
    }
    $data = require $path;
    if (!is_array($data)) {
        throw new RuntimeException("Expected an array in $path.");
    }
    return $data;
}

$target = filter_var(getenv('ESPO_TIMEOUT'), FILTER_VALIDATE_INT, ['options' => ['min_range' => 1]]);
if ($target === false || !is_file('data/config.php')) {
    throw new RuntimeException('Invalid timeout or missing data/config.php.');
}

require 'vendor/autoload.php';
$container = (new \Espo\Core\Application())->getContainer();
$config = $container->get('config');
$site = rtrim((string) $config->get('siteUrl'), '/');
if ($site !== rtrim(getenv('ESPO_SITE'), '/')) {
    throw new RuntimeException("Unexpected site URL: $site. Check EXPECTED_SITE.");
}
printf("Site: %s\n", $site);

$timeout = 'workflowSendRequestTimeout';
$targets = [
    $timeout => $target,
    'jobRunInParallel' => true,
    'bpmnRunInParallel' => true,
    'jobPeriodForReadyNotStarted' => 600,
];
if (getenv('ESPO_APP_LOG') === '1') {
    if (version_compare((string) $config->get('version'), '8.3.0', '<')) {
        throw new RuntimeException('App Log requires EspoCRM 8.3 or later. Set ENABLE_APP_LOG=0 for timeout only.');
    }
    $targets['logger.databaseHandler'] = true;
}

$changes = [];
foreach ($targets as $key => $value) {
    $current = $config->get($key);
    printf("%s = %s; target = %s\n", $key, json_encode($current), json_encode($value));
    if ($current !== $value) {
        $changes[$key] = $value;
    }
}
printf(
    "PHP CLI memory_limit = %s; target = 512M (verify the web PHP/FPM limit separately).\n",
    ini_get('memory_limit')
);
echo "Check Advanced Pack is version 3.10 or later in Administration > Extensions.\n";

$mode = getenv('ESPO_MODE');
if ($mode === 'verify') {
    if ($changes) {
        throw new RuntimeException('Verification failed. Review the effective config and the backup from the apply step.');
    }
    echo "Verified all requested settings.\n";
    exit;
}
if (!$changes) {
    echo "Already configured; no changes needed.\n";
    exit;
}

foreach (['data/config-override.php', 'data/config-internal-override.php', 'data/state.php'] as $path) {
    $data = readConfig($path);
    foreach (array_keys($changes) as $key) {
        $configKey = $key === 'logger.databaseHandler' ? 'logger' : $key;
        if (array_key_exists($configKey, $data)) {
            throw new RuntimeException("Setting $configKey is managed in $path. No changes made.");
        }
    }
}

if (isset($changes['logger.databaseHandler'])) {
    $main = readConfig('data/config.php');
    $internal = readConfig('data/config-internal.php');
    if (array_key_exists('logger', $main) && array_key_exists('logger', $internal)) {
        throw new RuntimeException('Logger configuration is split between main and internal config. No changes made.');
    }
    $logger = $internal['logger'] ?? $main['logger'] ?? [];
    if (!is_array($logger)) {
        throw new RuntimeException('Expected logger configuration to be an array. No changes made.');
    }
    $logger['databaseHandler'] = true;
    unset($changes['logger.databaseHandler']);
    $changes['logger'] = $logger;
}

$writer = $container->get('injectableFactory')->create(\Espo\Core\Utils\Config\ConfigWriter::class);
if ($mode === 'dry-run') {
    echo "Dry run passed; no changes made.\n";
    exit;
}
if ($mode !== 'apply') {
    throw new RuntimeException('Invalid mode.');
}

$backup = 'data/qfa-config-backup-' . gmdate('Ymd-His') . '-' . bin2hex(random_bytes(4));
if (!mkdir($backup, 0700)) {
    throw new RuntimeException('Could not create backup directory. No config changes made.');
}
foreach (['config.php', 'config-internal.php', 'state.php'] as $file) {
    if (is_file("data/$file") && !copy("data/$file", "$backup/$file")) {
        throw new RuntimeException("Could not back up $file. No config changes made.");
    }
}
printf("Backup: %s\n", $backup);

foreach ($changes as $key => $value) {
    $writer->set($key, $value);
}
$writer->save();
PHP
}

if [ "$APPLY" = 0 ]; then
    run_espo "$ESPO_CONTAINER" dry-run
    if [ -n "$ESPO_WORKER" ]; then
        run_espo "$ESPO_WORKER" dry-run
    fi
else
    if [ -n "$ESPO_WORKER" ]; then
        run_espo "$ESPO_WORKER" dry-run
    fi
    run_espo "$ESPO_CONTAINER" apply
    run_espo "$ESPO_CONTAINER" verify
    if [ -n "$ESPO_WORKER" ]; then
        run_espo "$ESPO_WORKER" verify
    fi
fi
