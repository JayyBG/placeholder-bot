import Fiddler;
import System.Text.RegularExpressions;
import System;
import System.IO;

class Handlers
{
    // Every attribute that can put two tickets in different pools.
    static var FIELDS = [
        "/Fortnite.com/Matchmaking:PlatformGroup",
        "/Fortnite.com/Matchmaking:Platform",
        "/Fortnite.com/Matchmaking:InputType",
        "/Fortnite.com/Matchmaking:LinkCode",
        "/Fortnite.com/Matchmaking:BuildId",
        "/Fortnite.com/Matchmaking:PlaylistVersion",
        "/Fortnite.com/Matchmaking:Region",
        "/Fortnite.com/Matchmaking:SubRegion",
        "/Fortnite.com/Matchmaking:Ranked",
        "/Fortnite.com/BattleRoyale/Matchmaking:TeamSize",
        "/Fortnite.com/BattleRoyale/Matchmaking:BuildMode"
    ];

    static var LOG_FILE = "C:\\fngw_pool_compare.log";

    static function Log(s: String)
    {
        Fiddler.FiddlerApplication.Log.LogString(s);
        try { File.AppendAllText(LOG_FILE, s + "\r\n"); } catch (e) { }
    }

    // Tag by client IP: the iPhone (main) and the Mac (bot) have distinct
    // IPs. UA is no longer a reliable discriminator — the bot now presents
    // the EOS SDK iOS UA on matchmaking calls, same as the main.
    static function Tag(oSession: Session): String
    {
        return oSession.clientIP;
    }

    static function DumpAttributes(tag: String, oSession: Session, blob: String)
    {
        Log("----- " + tag + "  ip=" + oSession.clientIP
            + "  ua=" + oSession.oRequest["User-Agent"]);
        Log("       " + oSession.RequestMethod + " " + oSession.host + oSession.PathAndQuery);
        for (var i = 0; i < FIELDS.Length; i++)
        {
            var m = Regex.Match(blob,
                "\"" + Regex.Escape(FIELDS[i]) + "\":\"?([^,}\"&]*)");
            if (m.Success)
                Log("       " + FIELDS[i] + " = " + m.Groups[1].Value);
        }
    }

    static function OnBeforeRequest(oSession: Session)
    {
        var url = oSession.fullUrl;
        var body = oSession.GetRequestBodyAsString();
        var blob = (body == null) ? "" : body;
        var tag = Tag(oSession);

        // Any matchmaking join: EOS v2 (body), legacy ticket (query).
        var isJoin = (blob.IndexOf("/Fortnite.com/Matchmaking:") >= 0)
                  || (url.IndexOf("/epic/matchmaking/") >= 0)
                  || (url.IndexOf("/matchmakingservice/ticket") >= 0);
        if (isJoin)
        {
            Log("================================================================");
            Log("JOIN  " + tag);
            DumpAttributes(tag, oSession, blob + "&" + oSession.PathAndQuery);
            Log("       [raw body] " + blob);
            Log("       [query] " + oSession.PathAndQuery);
        }

        // Session + gamesession handshake: the header question.
        if (url.IndexOf("/gamesession/v2/account/") >= 0
            || url.IndexOf("/matchmaking/session/") >= 0
            || url.IndexOf("/game/v2/matchmaking/account/") >= 0)
        {
            Log("SESSION " + tag + " " + oSession.RequestMethod + " "
                + oSession.host + oSession.PathAndQuery);
            Log("       Authorization = " + oSession.oRequest["Authorization"]);
            Log("       User-Agent    = " + oSession.oRequest["User-Agent"]);
        }
    }

    static function OnBeforeResponse(oSession: Session)
    {
        var url = oSession.fullUrl;
        if (url.IndexOf("/epic/matchmaking/") >= 0
            || url.IndexOf("/matchmakingservice/ticket") >= 0)
        {
            var tag = Tag(oSession);
            Log("RESP  " + tag + " " + oSession.responseCode + "  " + oSession.host + oSession.PathAndQuery);
            try
            {
                Log("       [resp body] " + oSession.GetResponseBodyAsString());
            }
            catch (e) { }
        }
    }
}
