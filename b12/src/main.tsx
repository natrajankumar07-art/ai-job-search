import React from 'react';
import { createRoot } from 'react-dom/client';
import Workspace from './components/Workspace';
import './styles/global.css';

const root = document.getElementById('root');
if (!root) throw new Error('Workspace root element is missing');

createRoot(root).render(
  <React.StrictMode>
    <Workspace />
  </React.StrictMode>,
);
