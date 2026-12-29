<?php
/*
 * The two OPNsense settings leaseflows needs besides its own files:
 *
 *   1. the remote syslog destination that carries "pfstats" also forwards "leaseflow";
 *   2. Suricata writes the TLS and QUIC server names to its local eve.json. Without this a
 *      TLS 1.3 connection is logged with no name at all. Suricata has one setting for all
 *      its interfaces, so names of the other segments are then in that file too. leaseflows
 *      reads the lease interface only, and nothing else ships the file.
 *
 *   php log-settings.php [--apply]
 *   php log-settings.php --revert [--apply]
 *
 * Run from /usr/local/opnsense/mvc, after install.sh has registered the program. Dry run by
 * default: prints before and after, validates through the models, saves nothing. --apply saves
 * and does what the GUI's Apply does, only for a part that changed: it restarts syslog-ng, and
 * Suricata, which listens on a copy of the traffic, so a restart interrupts inspection for some
 * seconds and no connection. It stops when Suricata runs inline. A run that was interrupted
 * after saving is completed by the next one: what counts is the configuration the services
 * read, not only the saved one. It fails when a service does not run afterwards.
 */
require_once 'script/load_phalcon.php';
use OPNsense\Core\Config;

const PROGRAM = 'leaseflow';
const TLS_FIELDS = 'subject,issuer,sni';

$apply = in_array('--apply', $argv, true);
$revert = in_array('--revert', $argv, true);
foreach (array_slice($argv, 1) as $arg) {
    if (!in_array($arg, ['--apply', '--revert'], true)) {
        fwrite(STDERR, "usage: php log-settings.php [--revert] [--apply]\n");
        exit(2);
    }
}

function stop_on_errors($model, $what)
{
    $errors = [];
    foreach ($model->performValidation() as $msg) {
        $errors[] = $msg->getField() . ': ' . $msg->getMessage();
    }
    if ($errors) {
        fwrite(STDERR, "$what: validation failed, nothing saved:\n  " . implode("\n  ", $errors) . "\n");
        exit(1);
    }
}

Config::getInstance()->lock();

$syslog = new \OPNsense\Syslog\Syslog();
$syslogChanged = false;
$found = false;
foreach ($syslog->destinations->destination->iterateItems() as $uuid => $dest) {
    $programs = array_filter(explode(',', (string)$dest->program), 'strlen');
    if (!in_array($revert ? PROGRAM : 'pfstats', $programs, true)) {
        continue;
    }
    $found = true;
    $new = array_values(array_diff($programs, [PROGRAM]));
    if (!$revert) {
        $new[] = PROGRAM;
    }
    echo "syslog destination $uuid\n  before: " . implode(',', $programs) . "\n  after:  " . implode(',', $new) . "\n";
    if (array_diff($new, $programs) || array_diff($programs, $new)) {
        $dest->program = implode(',', $new);
        $syslogChanged = true;
    }
}
if (!$found && !$revert) {
    fwrite(STDERR, "no remote syslog destination forwards pfstats: set that up first\n");
    exit(1);
}

$ids = new \OPNsense\IDS\IDS();
if (!$revert && (string)$ids->general->mode !== 'pcap') {
    fwrite(STDERR, "Suricata mode is '" . (string)$ids->general->mode . "', not pcap: a restart could cut traffic\n");
    exit(1);
}
$log = $ids->general->eveLog;
$wantFields = $revert ? '' : TLS_FIELDS;
$wantQuic = $revert ? '0' : '1';
echo "suricata eve.json\n  before: tls fields '" . (string)$log->tls->custom . "', quic " . (string)$log->quic->enable . "\n";
echo "  after:  tls fields '$wantFields', quic $wantQuic\n";
$idsChanged = (string)$log->tls->custom !== $wantFields || (string)$log->quic->enable !== $wantQuic;
$log->tls->custom = $wantFields;
$log->quic->enable = $wantQuic;

// Saved is not enough: an earlier run may have stopped before the services got it.
function rendered($file, $needle)
{
    return strpos((string)@file_get_contents($file), $needle) !== false;
}
$syslogReload = $syslogChanged || rendered('/usr/local/etc/syslog-ng.conf.d/syslog-ng-destinations.conf', PROGRAM) === $revert;
$idsReload = $idsChanged || rendered('/usr/local/etc/suricata/suricata.yaml', 'custom: [' . TLS_FIELDS . ']') === $revert;

if (!$syslogReload && !$idsReload) {
    echo "nothing to change\n";
    exit(0);
}
stop_on_errors($syslog, 'syslog');
stop_on_errors($ids, 'suricata');
if (!$apply) {
    echo "dry run OK, nothing saved\n";
    exit(0);
}
if ($syslogChanged) {
    $syslog->serializeToConfig();
}
if ($idsChanged) {
    $ids->serializeToConfig();
}
Config::getInstance()->save();
Config::getInstance()->unlock();

$steps = [];
if ($syslogReload) {
    array_push($steps, 'template reload OPNsense/Syslog', 'syslog restart');
}
if ($idsReload) {
    array_push($steps, 'template reload OPNsense/IDS', 'ids install rules', 'ids restart');
}
foreach ($steps as $step) {
    echo "+ configctl $step: " . trim((string)shell_exec("/usr/local/sbin/configctl $step")) . "\n";
}
foreach (['syslog', 'ids'] as $service) {
    for ($try = 0; $try < 20; $try++) {
        $status = trim((string)shell_exec("/usr/local/sbin/configctl $service status"));
        if (strpos($status, 'is running') !== false) {
            break;
        }
        sleep(2);
    }
    echo "$service: $status\n";
    if (strpos($status, 'is running') === false) {
        fwrite(STDERR, "$service is not running after the change: start it in the GUI, then run this again\n");
        exit(1);
    }
}
echo "saved and loaded\n";
