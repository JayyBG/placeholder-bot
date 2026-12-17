import System;
import System.Windows.Forms;
import Fiddler;

class Handlers
{
    static function OnBeforeRequest(oSession: Session) {
    }

    static function OnBeforeResponse(oSession: Session) {
        if (oSession.HostnameIs("api.epicgames.dev") &&
            oSession.PathAndQuery.Contains("/epic/oauth/v2/token") &&
            oSession.responseCode == 200) {

            oSession.utilDecodeResponse();
            var body = oSession.GetResponseBodyAsString();

            if (body.Contains("refresh_token")) {
                var path = "C:\\Users\\jayja\\Desktop\\v2_token.json";
                var sw = new System.IO.StreamWriter(path, false);
                sw.Write(body);
                sw.Close();
                FiddlerObject.alert("TOKEN CAPTURED - saved to Desktop. Kill Fortnite NOW.");
            }
        }
    }
}
