import Fiddler;

// DISABLED.
// Xbox platform handling now lives in the Python bot through .env:
//   MM_PLATFORM=XBL
//   MM_PLATFORM_GROUP=XBL
//   MM_INPUT_TYPE=GAMEPAD
// Routing matchmaking through Fiddler breaks EOS seat assignment (tickets
// queue but never match), so leave FIDDLER_PROXY empty and do not run a rule
// that rewrites the matchmaking body.
class Handlers
{
	static function OnBeforeRequest(oSession: Session)
	{
		return;
	}
}
