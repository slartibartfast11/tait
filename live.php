#!/usr/bin/php
<?php

# Read Tait channel change from RS232 log file and decode

## FUNCTIONS

	date_default_timezone_set("Australia/Perth");

	function hex2chr($hexchar1, $hexchar2) {

		return pack('H*',($hexchar1.$hexchar2));
	}

	function chr2bin($chr) {
		return str_pad(decbin(ord($chr)), 8, 0, STR_PAD_LEFT);
	}

	function bitstrip($gpschar,$j ) {
	 # Set first $i bits in the given character to zero
		$bin = chr2bin($gpschar);
	 	for ($i=0 ; $i < $j; $i++)
			{
			 $bin[$i] = 0;
			}

	return sprintf('%02X', bindec($bin));
}

	function latsign($gpschar) {
	 	$bin = chr2bin($gpschar);
		# Work out the lattitude sign
		if ( $bin[3] == FALSE) {
			return "N";
		} else {
			return "S";
		       }
}

	function longsign($gpschar) {
		# Work out the longtitude sign
		$bin = chr2bin($gpschar);
		if ( $bin[4] == FALSE) {
			return "E";
		} else {
			return "W";
			}
}

## MAIN
# Open logfile

	
	if ($argc == 2 ) {
	  $radioname = $argv[1];
	} else {
	  $radioname = "";
	}
       
        $logfile = fopen ("php://stdin", "r");

	$channel = 0;
	$linenumber = 1;
	$linenumberchannel = FALSE;

	while (!feof($logfile)) {
	$logline = fgets($logfile);
	$linenumber++;

	# Channel change data
	$tm8100chars = ".p05212";
	$tm8200chars = ".p09212020";
	$tm8100scr = ".p04211";
	$tm8200scr = ".p09211020";

	$tm8100candidate = strstr($logline,$tm8100chars,false);
	$tm8200candidate = strstr($logline,$tm8200chars,false);
	$tm8100scanning = strstr($logline,$tm8100scr,false);
	$tm8200scanning = strstr($logline,$tm8200scr,false);


	if ($tm8100candidate !== FALSE) {
		$channel = intval($tm8100candidate[7].$tm8100candidate[8]);
		$linenumberchannel = TRUE;
		}
	if ($tm8200candidate !== FALSE) {
		$channel = intval($tm8200candidate[10].$tm8200candidate[11].$tm8200candidate[12]);
		$linenumberchannel = TRUE;
		}

	if (($tm8100scanning !== FALSE)	 || ($tm8200scanning !== FALSE)) 
		{
		$channel = -1;
		$linenumberchannel = TRUE;
		}

	if (($channel !== 0 )  && ($channel !== -1) && ($linenumberchannel == TRUE)) {
	    $outfile = fopen("/run/shm/".$radioname.".log","w+");
	    fwrite($outfile,$radioname. "- Ch: " . $channel. "\n");
	    fclose($outfile);

	    }
	if (($channel == -1) && ($linenumberchannel == TRUE)) {
	    $outfile = fopen("/run/shm/".$radioname.".log","w+");
	    fwrite($outfile,$radioname. "- (scanning)\n");
	    fclose($outfile);
	    }

	$linenumberchannel = FALSE;
}
		

# Close logfile
	fclose($logfile);

?>

