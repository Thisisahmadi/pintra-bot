<?php
/**
 * Pintra Bot — Lightweight NovinoPay Callback Redirect Relay
 *
 * Upload this single file to your registered Iranian domain, e.g.:
 *   https://yourdomain.ir/pay/relay.php
 *
 * Then set in /opt/pintra-bot/.env on your bot server:
 *   NOVINOPAY_CALLBACK_URL=https://yourdomain.ir/pay/relay.php
 *
 * No secrets, no database, and no CMS changes required.
 * Verification is always performed server-to-server by Pintra Bot.
 */

// Set this to your Pintra Bot public callback URL (behind ArvanCloud):
$PINTRA_CALLBACK_TARGET = 'https://YOUR-BOT-DOMAIN-OR-PORT/pay/callback';

header('Cache-Control: no-store, no-cache, must-revalidate, max-age=0');
header('X-Robots-Tag: noindex, nofollow');

$params = [];
foreach ($_REQUEST as $k => $v) {
    $lk = strtolower((string) $k);
    if (in_array($lk, ['authority', 'paymentstatus', 'status', 'invoice_id'], true)) {
        $params[$k] = (string) $v;
    }
}

$query = http_build_query($params);
$dest = rtrim($PINTRA_CALLBACK_TARGET, '?&');
if ($query !== '') {
    $dest .= (strpos($dest, '?') === false ? '?' : '&') . $query;
}

header('Location: ' . $dest, true, 302);
exit;
