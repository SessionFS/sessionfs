import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { z } from 'zod'
import './index.css'
import App from './App.tsx'
import { applyTheme, getTheme } from './utils/theme'

// Zod probes for `new Function` support to compile faster parsers. The
// dashboard's Content-Security-Policy forbids eval, so skip the probe (which
// would otherwise log a CSP violation) and use the plain parser.
z.config({ jitless: true });

// Initialize theme from localStorage or system preference before first render
applyTheme(getTheme());

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
