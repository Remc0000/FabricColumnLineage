//-----------------------------------------------------------------------
// <copyright company="Microsoft Corporation">
//        Copyright (c) Microsoft Corporation.  All rights reserved.
//        Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>
//-----------------------------------------------------------------------

import { ErrorBoundary } from 'react-error-boundary';

import { useEffect, useState, type ReactNode } from 'react';
import App, { Explorer } from './App.tsx';
import { AuthGate } from './components/auth-gate.component';
import { AuthProvider } from './hooks/use-auth';
import { Manage } from './Manage';
import type { LineageSnapshot } from './lineage';
import { bootstrapAuth, type IAuthService } from './services/rayfin-auth.service';
import { ErrorFallback } from './ErrorFallback';
import { ThemeContext } from './hooks/theme.context';
import { useAppTheme } from './hooks/use-theme';

// The published lineage.json snapshot is intentionally public (metadata only).
// The management screen (#manage) and live runs call the app's functions, so
// they sit behind AuthProvider/AuthGate and the functions' admin allow-list.
function SignedIn({ children }: { children: ReactNode }) {
  const [service, setService] = useState<IAuthService>();
  useEffect(() => { void bootstrapAuth().then(setService); }, []);
  if (!service) return <main className="p-600" role="status">Connecting to Fabric…</main>;
  return <AuthProvider rayfinAuthService={service}><AuthGate>{children}</AuthGate></AuthProvider>;
}

const isManage = () => window.location.hash === '#manage';

export function Root() {
  const { isDark, toggleTheme } = useAppTheme();
  const [manage, setManage] = useState(isManage);
  const [live, setLive] = useState<LineageSnapshot>();
  useEffect(() => {
    const sync = () => setManage(isManage());
    window.addEventListener('hashchange', sync);
    return () => window.removeEventListener('hashchange', sync);
  }, []);
  const go = (hash: string) => { window.location.hash = hash; setManage(hash === '#manage'); };

  return (
    <ThemeContext.Provider value={{ isDark, toggleTheme }}>
      <ErrorBoundary FallbackComponent={ErrorFallback}>
        {manage || live
          ? <SignedIn>{live
            ? <Explorer data={live} onBack={() => { setLive(undefined); go('#manage'); }} />
            : <Manage onExplore={(data) => { setLive(data); go(''); }} onClose={() => go('')} />}</SignedIn>
          : <App onManage={() => go('#manage')} />}
      </ErrorBoundary>
    </ThemeContext.Provider>
  );
}
