import React from 'react'
import { createRoot } from 'react-dom/client'
import App from './App.jsx'
import './index.css'

try {
  const savedScheme = localStorage.getItem('alia-color-scheme')
  const meta = document.querySelector('meta[name="color-scheme"]')
  if (meta && (savedScheme === 'light' || savedScheme === 'dark')) {
    meta.content = savedScheme
  }
} catch {
  /* Ignore storage restrictions */
}

class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, error: null };
  }
  static getDerivedStateFromError(error) {
    return { hasError: true, error };
  }
  render() {
    if (this.state.hasError) {
      return <div className="boot-state">
        <h1>Alia needs a moment</h1>
        <p>Something went wrong. Your saved conversations have not been cleared.</p>
        <button onClick={() => window.location.reload()}>Reload app</button>
      </div>;
    }
    return this.props.children;
  }
}

createRoot(document.getElementById('root')).render(
  <ErrorBoundary>
    <App />
  </ErrorBoundary>
)
