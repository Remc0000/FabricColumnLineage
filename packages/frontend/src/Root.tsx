//-----------------------------------------------------------------------
// <copyright company="Microsoft Corporation">
//        Copyright (c) Microsoft Corporation.  All rights reserved.
//        Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>
//-----------------------------------------------------------------------

import { ErrorBoundary } from 'react-error-boundary';

import App from './App.tsx';
import { ErrorFallback } from './ErrorFallback';
import { ThemeContext } from './hooks/theme.context';
import { useAppTheme } from './hooks/use-theme';

// Intentionally public: the app only renders the owner-approved static
// lineage.json snapshot of dummy (Jaffle Shop) metadata. It calls no Rayfin
// data, storage, functions or connector services, so no session is needed.
// Wrap any future protected feature in AuthProvider/AuthGate.
export function Root() {
  const { isDark, toggleTheme } = useAppTheme();

  return (
    <ThemeContext.Provider value={{ isDark, toggleTheme }}>
      <ErrorBoundary FallbackComponent={ErrorFallback}>
        <App />
      </ErrorBoundary>
    </ThemeContext.Provider>
  );
}
