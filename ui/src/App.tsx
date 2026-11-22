import { useEffect, useState } from "react";
import { getToken, onSignedOut, signOut } from "./api/auth";
import { Chat } from "./Chat";
import { Mark } from "./Mark";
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
      <a className="skip-link" href="#main">
        Skip to main content
      </a>
      <header className="topbar">
        <h1 className="brand">
          <Mark />
          sentrel
        </h1>
        <SitePicker value={siteId} onChange={setSiteId} />
        <nav className="topbar-actions" aria-label="API reference and sign out">
          <a href="/api/v1/docs">API reference</a>
          <button type="button" className="button-quiet" onClick={signOut}>
            Sign out
          </button>
        </nav>
      </header>
      <main id="main" tabIndex={-1}>
        {siteId ? (
          <div className="workspace">
            {/* Keyed by site: switching sites remounts everything below, clearing the chat. */}
            <StatusTable key={siteId} siteId={siteId} />
            <Chat key={`chat-${siteId}`} />
          </div>
        ) : (
          <p className="placeholder">No site selected. Sites you can see are listed in the header.</p>
        )}
      </main>
    </>
  );
}
