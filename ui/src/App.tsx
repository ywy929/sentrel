import { useEffect, useState } from "react";
import { getToken, onSignedOut, signOut } from "./api/auth";
import { SignIn } from "./SignIn";
import { SitePicker } from "./SitePicker";
import { StatusTable } from "./StatusTable";

export function App() {
  const [signedIn, setSignedIn] = useState(() => getToken() !== null);
  const [siteId, setSiteId] = useState<string | null>(null);

  useEffect(
    () =>
      onSignedOut(() => {
        setSignedIn(false);
        setSiteId(null);
      }),
    [],
  );

  if (!signedIn) return <SignIn onSignedIn={() => setSignedIn(true)} />;

  return (
    <>
      <header>
        <strong>sentrel</strong>{" "}
        <SitePicker value={siteId} onChange={setSiteId} />{" "}
        <a href="/api/v1/docs">API reference</a>{" "}
        <button type="button" onClick={signOut}>
          Sign out
        </button>
      </header>
      <main>
        {siteId && (
          <div className="workspace">
            {/* Keyed by site: switching sites remounts everything below (and will clear the chat). */}
            <StatusTable key={siteId} siteId={siteId} />
            {/* The assistant chat panel goes here, beside the table. */}
          </div>
        )}
      </main>
    </>
  );
}
