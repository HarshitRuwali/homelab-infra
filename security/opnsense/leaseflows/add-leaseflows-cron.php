<?php
// Adds or removes the every-minute leaseflows cron job.
// usage: php add-leaseflows-cron.php dry|apply|remove
require_once('script/load_phalcon.php');

use OPNsense\Core\Config;
use OPNsense\Cron\Cron;

$mode = $argv[1] ?? 'dry';
if (!in_array($mode, ['dry', 'apply', 'remove'], true)) {
    fwrite(STDERR, "usage: php add-leaseflows-cron.php dry|apply|remove\n");
    exit(2);
}
$c = new Cron();
$found = null;
foreach ($c->jobs->job->iterateItems() as $uuid => $j) {
    if ((string)$j->command === 'leaseflows run') {
        $found = $uuid;
        break;
    }
}
if ($mode === 'remove') {
    if ($found === null) {
        echo "not present: nothing to remove\n";
        exit(0);
    }
    $c->jobs->job->del($found);
    $c->serializeToConfig();
    Config::getInstance()->save();
    echo "REMOVED $found (run: configctl template reload OPNsense/Cron; configctl cron restart)\n";
    exit(0);
}
if ($found !== null) {
    echo "already present: $found\n";
    exit(0);
}
$j = $c->jobs->job->add();
$j->setNodes([
    'enabled' => '1', 'minutes' => '*', 'hours' => '*', 'days' => '*', 'months' => '*',
    'weekdays' => '*', 'who' => 'root', 'command' => 'leaseflows run', 'parameters' => '',
    'description' => 'leaseflows: what the leased VMs sent and received, every minute',
]);
$msgs = [];
foreach ($c->performValidation() as $m) { $msgs[] = $m->getField() . ': ' . $m->getMessage(); }
if (count($msgs)) { echo "VALIDATION FAILED\n  " . implode("\n  ", $msgs) . "\n"; exit(3); }
echo "validation: ok\n";
if ($mode === 'apply') {
    $c->serializeToConfig();
    Config::getInstance()->save();
    echo "SAVED (run: configctl template reload OPNsense/Cron; configctl cron restart)\n";
} else {
    echo "DRY RUN: nothing saved\n";
}
