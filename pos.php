#!/usr/bin/php
<?php
// pos.php
//
// Decode Tait TM8000-series SDM GPS position and ANI-only bursts from a byte-faithful
// timestamped serial log, and (when available) associate bursts with the most recent
// channel/scan state observed in the same stream.
//
// Enhancements:
// - GPS bursts shorter than the full 17-byte payload are decoded as far as possible
//   and tagged "(partial)".
// - Full 17-byte GPS bursts are decoded once (no duplicate "partial" + full lines).
// - ANI-only bursts (0x82..0x8F) of 3 or 4 bytes are decoded; other short bursts are shown
//   as RAW with channel annotation.
//
// Usage:
//   php pos.php /tmp/radio2.log
//   cat /tmp/radio2.log | php pos.php
//
// Notes:
// - ASCII-only source and output.
// - GPS decode matches the user's original nibble/bitstrip method, with partial handling.

date_default_timezone_set("Australia/Perth");

function mask_top_bits(int $value, int $bits_to_zero): int
{
    $keep_bits = 8 - $bits_to_zero;
    if ($keep_bits <= 0) {
        return 0;
    }
    $mask = (1 << $keep_bits) - 1;
    return $value & $mask;
}

function lat_sign_from_flags(int $flags): string
{
    return (($flags & 0x10) === 0) ? "N" : "S";
}

function long_sign_from_flags(int $flags): string
{
    return (($flags & 0x08) === 0) ? "E" : "W";
}

function safe_int_from_hex(string $hex, int $start, int $len): int
{
    $part = substr($hex, $start, $len);
    if ($part === "" || preg_match('/^[0-9a-f]+$/i', $part) !== 1) {
        return 0;
    }
    return intval($part, 16);
}

function extract_timestamp(string $line): string
{
    if (strlen($line) < 2 || $line[0] !== "[") {
        return "";
    }
    $end = strpos($line, "]");
    if ($end === false) {
        return "";
    }
    return substr($line, 1, $end - 1);
}

function find_sdm_start_pos(string $line): int
{
    $len = strlen($line);
    for ($i = 0; $i < $len; $i++) {
        $b = ord($line[$i]);
        if ($b >= 0x80 && $b <= 0x8F) {
            return $i;
        }
    }
    return -1;
}

function parse_channel_progress(string $line, array &$state): void
{
    $tm8100_candidate_prefix = ".p05212";
    $tm8200_candidate_prefix = ".p09212020";
    $tm8100_scan_prefix = ".p04211";
    $tm8200_scan_prefix = ".p09211020";

    $pos = strpos($line, $tm8100_candidate_prefix);
    if ($pos !== false) {
        $idx = $pos + strlen($tm8100_candidate_prefix);
        $d1 = ($idx < strlen($line)) ? $line[$idx] : "";
        $d2 = ($idx + 1 < strlen($line)) ? $line[$idx + 1] : "";
        if (ctype_digit($d1) && ctype_digit($d2)) {
            $state["last_channel"] = intval($d1 . $d2);
            $state["last_channel_ts"] = $state["current_ts"];
            return;
        }
    }

    $pos = strpos($line, $tm8200_candidate_prefix);
    if ($pos !== false) {
        $idx = $pos + strlen($tm8200_candidate_prefix);
        $d1 = ($idx < strlen($line)) ? $line[$idx] : "";
        $d2 = ($idx + 1 < strlen($line)) ? $line[$idx + 1] : "";
        $d3 = ($idx + 2 < strlen($line)) ? $line[$idx + 2] : "";
        if (ctype_digit($d1) && ctype_digit($d2) && ctype_digit($d3)) {
            $state["last_channel"] = intval($d1 . $d2 . $d3);
            $state["last_channel_ts"] = $state["current_ts"];
            return;
        }
    }

    $pos_scan1 = strpos($line, $tm8100_scan_prefix);
    $pos_scan2 = strpos($line, $tm8200_scan_prefix);
    if ($pos_scan1 !== false || $pos_scan2 !== false) {
        $state["last_channel"] = -1;
        $state["last_channel_ts"] = $state["current_ts"];
        return;
    }
}

function channel_suffix(array $state): string
{
    if (!array_key_exists("last_channel", $state) || $state["last_channel"] === null) {
        return "";
    }
    if ($state["last_channel"] === -1) {
        return " Channel: (scanning)";
    }
    if ($state["last_channel"] > 0) {
        return " Channel: " . strval($state["last_channel"]);
    }
    return "";
}

function decode_gps_partial(string $timestamp, string $hex, int $payload_len, array $state): void
{
    // Decode whatever fields exist in a truncated GPS burst.
    $gps_status = (strlen($hex) >= 2) ? $hex[1] : "?";
    $unit_id = (strlen($hex) >= 6) ? ($hex[2] . $hex[3] . $hex[4] . $hex[5]) : "????";

    $time_str = "??:??:??";
    if ($payload_len >= 6) {
        $hour_b = safe_int_from_hex($hex, 6, 2);
        $min_b  = safe_int_from_hex($hex, 8, 2);
        $sec_b  = safe_int_from_hex($hex, 10, 2);

        $hour = sprintf("%02X", mask_top_bits($hour_b, 1));
        $min  = sprintf("%02X", mask_top_bits($min_b, 1));
        $sec  = sprintf("%02X", mask_top_bits($sec_b, 1));
        $time_str = $hour . ":" . $min . ":" . $sec;
    }

    $flags_str = "??";
    $lat_sign = "?";
    $lon_sign = "?";
    if ($payload_len >= 7) {
        $flags = safe_int_from_hex($hex, 12, 2);
        $flags_str = strtoupper(sprintf("%02X", $flags));
        $lat_sign = lat_sign_from_flags($flags);
        $lon_sign = long_sign_from_flags($flags);
    }

    echo "[" . $timestamp . "] ";
    echo "Hex: " . $hex;
    echo " GPS(partial) status: " . $gps_status;
    echo " Unit ID: " . $unit_id;
    echo " Time: " . $time_str;
    if ($payload_len >= 7) {
        echo " Flags: 0x" . $flags_str . " " . $lat_sign . "/" . $lon_sign;
    }
    echo " Len: " . strval($payload_len);
    echo channel_suffix($state);
    echo "\n";
}

function decode_gps_full(string $timestamp, string $hex, array $state): void
{
    $gps_status = $hex[1];
    $unit_id = $hex[2] . $hex[3] . $hex[4] . $hex[5];

    $hour_b = safe_int_from_hex($hex, 6, 2);
    $min_b  = safe_int_from_hex($hex, 8, 2);
    $sec_b  = safe_int_from_hex($hex, 10, 2);

    $hour = sprintf("%02X", mask_top_bits($hour_b, 1));
    $min  = sprintf("%02X", mask_top_bits($min_b, 1));
    $sec  = sprintf("%02X", mask_top_bits($sec_b, 1));

    $flags = safe_int_from_hex($hex, 12, 2);
    $lat_sign = lat_sign_from_flags($flags);
    $lon_sign = long_sign_from_flags($flags);

    $latdegrees1 = $hex[13];
    $latdegrees2 = $hex[14];
    $latdegrees3_masked = mask_top_bits(safe_int_from_hex($hex, 15, 1), 5);
    $latdegrees3 = strtoupper(dechex($latdegrees3_masked));
    $latdegrees4 = $hex[16];
    $latdegrees5 = $hex[17];
    $latdecimal  = $hex[18] . $hex[19];

    $longdegrees1_masked = mask_top_bits(safe_int_from_hex($hex, 20, 2), 3);
    $longdegrees1_str = strtoupper(sprintf("%02X", $longdegrees1_masked));
    $longdegrees2 = $hex[22];

    $longdegrees3_masked = mask_top_bits(safe_int_from_hex($hex, 23, 1), 5);
    $longdegrees3 = strtoupper(dechex($longdegrees3_masked));
    $longdegrees4 = $hex[24];
    $longdegrees5 = $hex[25];
    $longdecimal  = $hex[26] . $hex[27];

    $day_b = safe_int_from_hex($hex, 28, 2);
    $daycode = sprintf("%02X", mask_top_bits($day_b, 2));

    $speed_knts_str = $hex[30] . $hex[31] . $hex[32] . "." . $hex[33];
    $speed_kmh = floatval($speed_knts_str) * 1.852;

    $lat_display = $latdegrees1 . $latdegrees2 . "." . $latdegrees3 . $latdegrees4 . "." . $latdegrees5 . $latdecimal;
    $lon_display = $longdegrees1_str . $longdegrees2 . "." . $longdegrees3 . $longdegrees4 . "." . $longdegrees5 . $longdecimal;

    $latcombined = ((intval($latdegrees1) * 10) + intval($latdegrees2))
        + (intval($latdegrees3 . $latdegrees4) / 60.0)
        + (intval($latdegrees5 . $latdecimal) / 60000.0);
    if ($lat_sign === "S") {
        $latcombined = $latcombined * -1.0;
    }

    $lon_head = (intval($longdegrees1_str) * 10) + intval($longdegrees2);
    $loncombined = $lon_head
        + (intval($longdegrees3 . $longdegrees4) / 60.0)
        + (intval($longdegrees5 . $longdecimal) / 60000.0);
    if ($lon_sign === "W") {
        $loncombined = $loncombined * -1.0;
    }

    echo "[" . $timestamp . "] ";
    echo "Hex: " . $hex;
    echo " GPS status: " . $gps_status;
    echo " Unit ID: " . $unit_id;
    echo " Time: " . $hour . ":" . $min . ":" . $sec;
    echo " Lat: " . $lat_display . $lat_sign;
    echo " Long: " . $lon_display . $lon_sign;
    echo " Day: " . $daycode;
    echo " Speed " . round($speed_kmh, 1) . " km/h";
    echo channel_suffix($state);
    echo "\n";
    echo "https://maps.google.com/maps?z=12&t=m&q=loc:" . $latcombined . "+" . $loncombined . "\n";
}

function decode_ani_short(string $timestamp, string $hex, array $state): void
{
    $ani_status = (strlen($hex) >= 2) ? $hex[1] : "?";
    $unit_id = (strlen($hex) >= 6) ? ($hex[2] . $hex[3] . $hex[4] . $hex[5]) : "????";

    echo "[" . $timestamp . "] ";
    echo "Hex: " . $hex;
    echo " ANI";
    if (strlen($hex) !== 6 && strlen($hex) !== 8) {
        echo "(partial)";
    }
    echo " status: " . $ani_status;
    echo " Unit ID: " . $unit_id;
    echo channel_suffix($state);
    echo "\n";
}

// Open input.
$input = null;
if ($argc >= 2) {
    $input = $argv[1];
}

if ($input !== null && $input !== "-" && $input !== "") {
    $fh = fopen($input, "rb");
    if ($fh === false) {
        fwrite(STDERR, "ERROR: unable to open file: " . $input . "\n");
        exit(1);
    }
} else {
    $fh = fopen("php://stdin", "rb");
    if ($fh === false) {
        fwrite(STDERR, "ERROR: unable to read stdin\n");
        exit(1);
    }
}

$state = array(
    "current_ts" => "UNKNOWN",
    "last_channel" => null,
    "last_channel_ts" => "",
);

while (!feof($fh)) {
    $line = fgets($fh);
    if ($line === false) {
        break;
    }

    $ts = extract_timestamp($line);
    if ($ts === "") {
        $ts = "UNKNOWN";
    }
    $state["current_ts"] = $ts;

    parse_channel_progress($line, $state);

    $pos = find_sdm_start_pos($line);
    if ($pos < 0) {
        continue;
    }

    $payload = substr($line, $pos);
    $payload = rtrim($payload, "\r\n");
    if ($payload === "") {
        continue;
    }

    $hex = bin2hex($payload);
    $payload_len = strlen($payload);
    $start_byte = ord($payload[0]);

    // Full GPS (exactly 17 bytes) decoded once.
    if (($start_byte === 0x80 || $start_byte === 0x81) && $payload_len === 17) {
        decode_gps_full($ts, $hex, $state);
        continue;
    }

    // Partial GPS (shorter than 17 bytes).
    if (($start_byte === 0x80 || $start_byte === 0x81) && $payload_len < 17) {
        decode_gps_partial($ts, $hex, $payload_len, $state);
        continue;
    }

    // ANI-only bursts: 3 or 4 bytes, and also partial (1-2 bytes) if it happens.
    if ($start_byte >= 0x82 && $start_byte <= 0x8F && $payload_len <= 4) {
        decode_ani_short($ts, $hex, $state);
        continue;
    }

    echo "[" . $ts . "] RAW start=0x" . strtoupper(substr($hex, 0, 2)) . " len=" . $payload_len . " hex=" . $hex;
    $suffix = channel_suffix($state);
    if ($suffix !== "") {
        echo $suffix;
    }
    echo "\n";
}

fclose($fh);
exit(0);
?>
