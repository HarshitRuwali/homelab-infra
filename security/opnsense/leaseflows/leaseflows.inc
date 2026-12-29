<?php

/*
 * Registers the "leaseflow" syslog program so it can be selected as a source
 * application in a remote syslog destination (System > Settings > Logging).
 * The program itself is /usr/local/sbin/leaseflows.py, run every minute by a
 * cron job that calls the configd action "leaseflows run".
 */

function leaseflows_syslog()
{
    $logfacilities = [];

    $logfacilities['leaseflow'] = ['facility' => ['leaseflow']];

    return $logfacilities;
}
