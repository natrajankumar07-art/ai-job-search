import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './local.css';
import Workspace from '../src/components/Workspace';

createRoot(document.getElementById('root')!).render(<StrictMode><Workspace /></StrictMode>);
