import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import '@fontsource-variable/sofia-sans'
import '@fontsource-variable/sofia-sans-extra-condensed'
import './styles/base.css'
import './styles/app.css'
import './styles/landing.css'
import App from './App'
import Safe from './components/Safe'

createRoot(document.getElementById('root')).render(<StrictMode><Safe><App /></Safe></StrictMode>)
