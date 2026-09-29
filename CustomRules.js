import Fiddler;
import System.Collections;

// ---------------------------------------------------------------------------
// Fiddler Classic CustomRules.js
//
// Paste into Rules -> Customize Rules. Keeps the PlatformGroup rewrite
// unchanged, then logs both join bodies and prints a field diff.
//
// MAIN = the body carrying SubRegionPings (real client). Ignore the
// SubRegionPings and SocialPartyId DIFF rows — one is client-only, the other
// is random per ticket.
// ---------------------------------------------------------------------------

class Handlers
{
    static var KEYS = [
        "/Fortnite.com/Matchmaking:PlatformGroup",
        "/Fortnite.com/Matchmaking:Platform",
        "/Fortnite.com/Matchmaking:InputType",
        "/Fortnite.com/Matchmaking:LinkCode",
        "/Fortnite.com/Matchmaking:BuildId",
        "/Fortnite.com/Matchmaking:PlaylistVersion",
        "/Fortnite.com/Matchmaking:Region",
        "/Fortnite.com/Matchmaking:Ranked",
        "/Fortnite.com/Matchmaking:SquadFill",
        "/Fortnite.com/Matchmaking:Microphone",
        "/Fortnite.com/Matchmaking:Language",
        "/Fortnite.com/Matchmaking:SubRegion",
        "/Fortnite.com/Matchmaking:SubRegionPings",
        "/Fortnite.com/Matchmaking:SocialPartyId",
        "/Fortnite.com/BattleRoyale/Matchmaking:TeamSize",
        "/Fortnite.com/BattleRoyale/Matchmaking:BuildMode"
    ];

    static var MAIN = null;
    static var BOT = null;
    static var MAIN_KEYS = null;
    static var BOT_KEYS = null;

    static function Log(s)
    {
        Fiddler.FiddlerApplication.Log.LogString(s);
    }

    // Read one attribute value out of the JSON body without regex.
    static function ReadValue(body, key)
    {
        var needle = "\"" + key + "\"";
        var idx = body.IndexOf(needle);
        if (idx < 0) return null;
        var i = idx + needle.Length;
        while (i < body.Length && body.Substring(i, 1) != ":") i++;
        i++;
        while (i < body.Length && body.Substring(i, 1) == " ") i++;
        if (i >= body.Length) return "";
        var c = body.Substring(i, 1);
        if (c == "\"")
        {
            var j = body.IndexOf("\"", i + 1);
            if (j < 0) return body.Substring(i + 1);
            return body.Substring(i + 1, j - (i + 1));
        }
        if (c == "[")
        {
            var j2 = body.IndexOf("]", i + 1);
            if (j2 < 0) return body.Substring(i);
            return body.Substring(i, j2 - i + 1);
        }
        if (c == "{")
        {
            return "<present>";
        }
        var j3 = i;
        while (j3 < body.Length)
        {
            var d = body.Substring(j3, 1);
            if (d == "," || d == "}") break;
            j3++;
        }
        return body.Substring(i, j3 - i);
    }

    // Every "/Path:Key" that appears in the body, whatever it is.
    static function AllKeys(body)
    {
        var keys = new Hashtable();
        var pos = 0;
        while (true)
        {
            var i = body.IndexOf("\"/", pos);
            if (i < 0) break;
            var j = body.IndexOf("\"", i + 2);
            if (j < 0) break;
            keys[body.Substring(i + 1, j - (i + 1))] = 1;
            pos = j + 1;
        }
        return keys;
    }

    static function Extract(body)
    {
        var h = new Hashtable();
        for (var i = 0; i < KEYS.length; i++)
        {
            var v = ReadValue(body, KEYS[i]);
            if (v != null) h[KEYS[i]] = v;
        }
        // Mirror the rewrite so shown values reflect the wire.
        if (h["/Fortnite.com/Matchmaking:PlatformGroup"] == "All")
            h["/Fortnite.com/Matchmaking:PlatformGroup"] = "XBX";
        return h;
    }

    static function SplitList(s)
    {
        var inner = s.Substring(1, s.Length - 2);
        var raw = inner.Split(",".charAt(0));
        var items = [];
        for (var i = 0; i < raw.Length; i++)
        {
            var t = raw[i].Trim().Replace("\"", "");
            if (t.Length > 0) items[items.length] = t;
        }
        return items;
    }

    static function ListContains(arr, x)
    {
        for (var i = 0; i < arr.length; i++)
            if (arr[i] == x) return true;
        return false;
    }

    // Arrays (SubRegion) are order-insensitive.
    static function SameValue(a, b)
    {
        if (a == null) a = "";
        if (b == null) b = "";
        var left = a.ToString().Trim();
        var right = b.ToString().Trim();
        if (left.Length >= 2 && right.Length >= 2
            && left.Substring(0, 1) == "[" && right.Substring(0, 1) == "[")
        {
            var la = SplitList(left);
            var lb = SplitList(right);
            if (la.length != lb.length) return false;
            for (var i = 0; i < la.length; i++)
                if (!ListContains(lb, la[i])) return false;
            return true;
        }
        return left == right;
    }

    static function Diff()
    {
        Log("################ POOL DIFF: MAIN vs BOT ################");
        var mism = 0;
        for (var i = 0; i < KEYS.length; i++)
        {
            var k = KEYS[i];
            var mv = (MAIN[k] == null) ? "<missing>" : MAIN[k].ToString();
            var bv = (BOT[k] == null) ? "<missing>" : BOT[k].ToString();
            var same = SameValue(MAIN[k], BOT[k]);
            if (!same) mism++;
            Log((same ? "   ok   " : "  DIFF  ") + k
                + " | MAIN=" + mv + "  BOT=" + bv);
        }
        var ke = MAIN_KEYS.Keys.GetEnumerator();
        while (ke.MoveNext())
        {
            var kk = ke.Current.ToString();
            if (BOT_KEYS[kk] == null) Log("  ONLY MAIN: " + kk);
        }
        ke = BOT_KEYS.Keys.GetEnumerator();
        while (ke.MoveNext())
        {
            var kk = ke.Current.ToString();
            if (MAIN_KEYS[kk] == null) Log("  ONLY BOT : " + kk);
        }
        Log("  ==> mismatches = " + mism
            + (mism == 0
               ? "  (identical -> split is account-side rank/MMR bucket)"
               : ""));
    }

    static function OnBeforeRequest(oSession: Session)
    {
        // ==== matchmaking rewrite: DISABLED ====
        // Xbox attributes are set by the Python bot (.env MM_PLATFORM*), and
        // proxying matchmaking through Fiddler prevents EOS tickets matching.
        // oSession.utilReplaceInRequest('","/Fortnite.com/Matchmaking:PlatformGroup":"All","/', '","/Fortnite.com/Matchmaking:PlatformGroup":"XBX","/');

        // Swap the requested playlist in the request URL.
        oSession.fullUrl = oSession.fullUrl.Replace(
            "playlist_respawn_alt_minimobile",
            "playlist_habanero_nobuild_timberstake_squads");

        // Ranked->Unranked on the wire. DISABLED: it contaminated the test and
        // the client's ranked UI can reject a casual session. Re-enable only
        // after the clean test below fails.
        // oSession.utilReplaceInRequest('"/Fortnite.com/Matchmaking:Ranked":"Ranked"', '"/Fortnite.com/Matchmaking:Ranked":"Unranked"');

        var body = oSession.GetRequestBodyAsString();
        if (body == null) body = "";

        // Party-service traffic: endpoint + auth + the main's party id.
        if (oSession.host.IndexOf("party") >= 0
            || oSession.PathAndQuery.IndexOf("/party/") >= 0)
        {
            Log("PARTY " + oSession.RequestMethod + " " + oSession.fullUrl);
            Log("   Authorization    = " + oSession.oRequest["Authorization"]);
            Log("   X-Epic-Device-ID = " + oSession.oRequest["X-Epic-Device-ID"]);
            Log("   Content-Type     = " + oSession.oRequest["Content-Type"]);
            Log("   [body] " + body);
        }

        if (body.IndexOf("/Fortnite.com/Matchmaking:") < 0) return;
        if (body.IndexOf("\"attributes\"") < 0) return;
        if (body.IndexOf("\"playerId\"") < 0) return;
        var isMain = body.IndexOf("SubRegionPings") >= 0;
        var h = Extract(body);
        var kset = AllKeys(body);
        if (isMain) { MAIN = h; MAIN_KEYS = kset; }
        else { BOT = h; BOT_KEYS = kset; }

        Log("==== JOIN " + (isMain ? "MAIN" : "BOT")
            + "  ip=" + oSession.clientIP + " ====");
        for (var i = 0; i < KEYS.length; i++)
        {
            var v = h[KEYS[i]];
            if (v != null) Log("   " + KEYS[i] + " = " + v);
        }

        if (isMain) Log("   [raw MAIN] " + body);

        if (MAIN != null && BOT != null) Diff();
    }

    // Surface any response that looks like it carries a rank/MMR so the
    // fortnite.gg (or client) ranked endpoint is easy to find.
    static function OnBeforeResponse(oSession: Session)
    {
        var u = oSession.fullUrl.ToLower();
        var interesting = (u.IndexOf("rank") >= 0
            || u.IndexOf("statsproxy") >= 0
            || u.IndexOf("/stats") >= 0
            || u.IndexOf("leaderboard") >= 0
            || u.IndexOf("mmr") >= 0);
        var body = "";
        try { body = oSession.GetResponseBodyAsString(); } catch (e) { return; }
        if (!interesting && body.IndexOf("Unreal") < 0
            && body.IndexOf("Platinum") < 0)
            return;
        var snippet = body.Length > 600 ? body.Substring(0, 600) : body;
        Log("STATS-RESP " + oSession.responseCode + " " + oSession.fullUrl);
        Log("   [body] " + snippet);
    }
}
