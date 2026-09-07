import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import { i18nReady } from './i18n'
import App from './App.tsx'
import { loadBrand } from './brand'

// Only English is bundled (#3175). Wait for the language in use, so the first
// paint is not English or raw keys; a slow network gets English after 3 s and
// switches when the file arrives.
const LANGUAGE_WAIT_MS = 3000

// Display brand (name + logo) comes from /brand.json; resolve it before the
// first render so the sidebar and login page never flash the default.
Promise.all([
  Promise.race([i18nReady, new Promise((resolve) => setTimeout(resolve, LANGUAGE_WAIT_MS))]).catch(() => {}),
  loadBrand().catch(() => {}),
]).then(() => {
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  )
})
