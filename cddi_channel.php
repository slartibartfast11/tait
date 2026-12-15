#!/usr/bin/php
<?php
/*
  cddi_channel.php

  Decode Tait TM8100/TM8200 CCDI PROGRESS "User Initiated Channel Change" frames (PTYPE=21)
  from stdin and output a one-line status suitable for metadata systems.

  This version is tuned to your observed real-world behaviour:
    - PARA1 == 1 is treated as "(scanning)"
    - PARA1 == 9 is treated as "(invalid)"
    - Other PARA1 values are treated as a usable channel selection (display the channel number)

  Input:  lines from a serial log (timestamps/noise are fine). The script searches each line
          for CCDI progress frames that begin with ".p" or "p".

  Output (normal mode):
    Writes /run/shm/<radioname>.log atomically, only when the displayed status changes.

  Output (--debug):
    Prints "DEBUG: <text>" to stdout, only when the displayed status changes.
    No /run/shm writes are performed.

  Output (--trace):
    Prints every valid PTYPE=21 decode, including raw frame, checksum verdict, and parsed fields.

  Observed forms:
    TM8200: p09 21 <para1><ZZCCCC><chk>
    TM8100: p05 21 <para1><CC><chk>   and/or  p04 21 <para1><x><chk>  (where para1==1 indicates scanning)

  Notes:
    - Checksum is verified before acting on a frame.
    - The checksum is computed over IDENT+SIZE+PARAMETERS (i.e. everything except the final checksum byte),
      as ASCII bytes, then two's-complement of the low 8-bit sum.
*/

date_default_timezone_set("Australia/Perth");

function usage($exit_code)
{
    $self = basename(__FILE__);
    $msg = ""
        . "Usage:\n"
        . "  php ./$self <radioname> [--debug] [--trace] [--outdir <dir>]\n"
        . "\n"
        . "Examples:\n"
        . "  tail -F /tmp/radio3.log | php ./$self TEST\n"
        . "  cat /tmp/radio3.log | php ./$self TEST --debug\n"
        . "  tail -F /tmp/radio3.log | php ./$self TEST --trace\n"
        . "\n"
        . "Options:\n"
        . "  --debug        Print what would be written, do not write files.\n"
        . "  --trace        Print detailed decode info for every valid PTYPE=21 frame.\n"
        . "  --outdir <dir> Output directory for <radioname>.log (default: /run/shm)\n"
        . "  --help         Show this help.\n";
    fwrite(STDERR, $msg);
    exit($exit_code);
}

function ccdi_checksum_hex($body_ascii)
{
    $sum = 0;
    $len = strlen($body_ascii);
    for ($i = 0; $i < $len; $i++) {
        $sum = ($sum + ord($body_ascii[$i])) & 0xFF;
    }
    $chk = ((-$sum) & 0xFF);
    return sprintf("%02X", $chk);
}

function find_progress_frames_in_line($line)
{
    // Extract candidates like ".p092120201126C" (with or without the dot).
    // The charset is restricted to hex chars because the protocol uses ASCII hex for fields.
    $frames = array();
    if (preg_match_all('/(?:^|[^A-Za-z0-9])\.?(p[0-9A-Fa-f]{2}[0-9A-Fa-f]{3,})/', $line, $m)) {
        foreach ($m[1] as $candidate) {
            $frames[] = $candidate;
        }
    }
    return $frames;
}

function map_state_from_para1($para1)
{
    // Empirical mapping based on your radios/logs:
    //   1 => scanning
    //   9 => invalid
    //   everything else => treat as a displayable channel selection
    if ($para1 === 1) {
        return 'scanning';
    }
    if ($para1 === 9) {
        return 'invalid';
    }
    return 'single';
}

function parse_progress_21_frame($frame)
{
    // Returns:
    //   ['ok' => true, 'state' => 'single'|'scanning'|'invalid', 'channel' => int|null, 'zone' => int|null, 'para1' => int|null]
    // or:
    //   ['ok' => false]

    $frame = trim($frame);
    if ($frame === "" || $frame[0] !== "p") {
        return array('ok' => false);
    }

    if (strlen($frame) < 1 + 2 + 2 + 2) {
        return array('ok' => false);
    }

    $recv_chk = strtoupper(substr($frame, -2));
    if (!preg_match('/^[0-9A-F]{2}$/', $recv_chk)) {
        return array('ok' => false);
    }

    $body = substr($frame, 0, -2);
    $calc_chk = ccdi_checksum_hex($body);
    if ($calc_chk !== $recv_chk) {
        return array('ok' => false);
    }

    $size_hex = strtoupper(substr($body, 1, 2));
    $ptype = substr($body, 3, 2);
    if ($ptype !== "21") {
        return array('ok' => false);
    }

    $after_ptype = substr($body, 5);

    // TM8200 long form: PARA1 (1 digit) + PARA2 (6 digits: ZZCCCC)
    if (preg_match('/^([0-9])([0-9]{6})$/', $after_ptype, $m)) {
        $para1 = intval($m[1], 10);
        $para2 = $m[2];

        $zone = intval(substr($para2, 0, 2), 10);
        $chan = intval(substr($para2, 2, 4), 10);

        $state = map_state_from_para1($para1);
        return array('ok' => true, 'state' => $state, 'channel' => $chan, 'zone' => $zone, 'para1' => $para1, 'size' => $size_hex);
    }

    // TM8100 medium form: PARA1 (1 digit) + PARA2 (2 digits)
    if (preg_match('/^([0-9])([0-9]{2})$/', $after_ptype, $m)) {
        $para1 = intval($m[1], 10);
        $chan = intval($m[2], 10);

        $state = map_state_from_para1($para1);
        // If scanning/invalid, channel number is not useful for display.
        if ($state !== 'single') {
            $chan = null;
        }

        return array('ok' => true, 'state' => $state, 'channel' => $chan, 'zone' => null, 'para1' => $para1, 'size' => $size_hex);
    }

    // TM8100 short "size=04" scanning marker observed: p04211068
    // This decodes as: SIZE=04, PTYPE=21, then two digits "10".
    // Empirically, this corresponds to scanning state, not "Channel 10".
    if ($size_hex === "04" && preg_match('/^([0-9]{2})$/', $after_ptype, $m)) {
        $pair = $m[1];
        $para1 = intval($pair[0], 10);  // first digit
        $state = map_state_from_para1($para1);

        return array('ok' => true, 'state' => $state, 'channel' => null, 'zone' => null, 'para1' => $para1, 'size' => $size_hex);
    }

    // Fallback: short form with PARA2 only (2 digits). Treat as a channel number.
    if (preg_match('/^([0-9]{2})$/', $after_ptype, $m)) {
        $chan = intval($m[1], 10);
        return array('ok' => true, 'state' => 'single', 'channel' => $chan, 'zone' => null, 'para1' => null, 'size' => $size_hex);
    }

    return array('ok' => false);
}

function render_status_text($radioname, $parsed)
{
    if ($parsed['state'] === 'single' && $parsed['channel'] !== null) {
        return $radioname . "- Ch: " . intval($parsed['channel']);
    }
    if ($parsed['state'] === 'scanning') {
        return $radioname . "- (scanning)";
    }
    if ($parsed['state'] === 'invalid') {
        return $radioname . "- (invalid)";
    }
    return null;
}

function write_status_if_changed($outdir, $radioname, $text, &$last_text, $debug)
{
    if ($text === null) {
        return;
    }
    if ($last_text !== null && $text === $last_text) {
        return;
    }

    if ($debug) {
        fwrite(STDOUT, "DEBUG: " . $text . "\n");
        fflush(STDOUT);
        $last_text = $text;
        return;
    }

    $path = rtrim($outdir, "/") . "/" . $radioname . ".log";
    $tmp = $path . ".tmp";

    $fh = @fopen($tmp, "w");
    if ($fh === false) {
        return;
    }
    fwrite($fh, $text . "\n");
    fclose($fh);

    @rename($tmp, $path);
    $last_text = $text;
}

/* ---- argument parsing ---- */

$debug = false;
$trace = false;
$outdir = "/run/shm";
$radioname = null;

for ($i = 1; $i < $argc; $i++) {
    $arg = $argv[$i];

    if ($arg === "--help") {
        usage(0);
    }
    if ($arg === "--debug") {
        $debug = true;
        continue;
    }
    if ($arg === "--trace") {
        $trace = true;
        continue;
    }
    if ($arg === "--outdir") {
        if ($i + 1 >= $argc) {
            usage(2);
        }
        $outdir = $argv[$i + 1];
        $i++;
        continue;
    }

    if ($radioname === null) {
        $radioname = $arg;
        continue;
    }
}

if ($radioname === null || $radioname === "") {
    usage(2);
}

$last_text = null;

/* ---- main loop ---- */

$stdin = fopen("php://stdin", "r");
if ($stdin === false) {
    exit(1);
}

while (!feof($stdin)) {
    $line = fgets($stdin);
    if ($line === false) {
        break;
    }

    $frames = find_progress_frames_in_line($line);
    if (count($frames) === 0) {
        continue;
    }

    foreach ($frames as $frame) {
        $parsed = parse_progress_21_frame($frame);
        if (!isset($parsed['ok']) || $parsed['ok'] !== true) {
            continue;
        }

        if ($trace) {
            $z = ($parsed['zone'] === null) ? "-" : strval($parsed['zone']);
            $c = ($parsed['channel'] === null) ? "-" : strval($parsed['channel']);
            $p = ($parsed['para1'] === null) ? "-" : strval($parsed['para1']);
            $s = isset($parsed['size']) ? $parsed['size'] : "-";
            fwrite(STDOUT, "TRACE: frame=" . $frame . " size=" . $s . " para1=" . $p . " zone=" . $z . " chan=" . $c . " state=" . $parsed['state'] . "\n");
            fflush(STDOUT);
        }

        $text = render_status_text($radioname, $parsed);
        write_status_if_changed($outdir, $radioname, $text, $last_text, $debug);
    }
}

fclose($stdin);
exit(0);
?>
