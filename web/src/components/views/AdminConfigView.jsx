import React, { useCallback } from 'react';
import { ConfigPage } from '../admin/config';
import { toast } from '../v2/primitives';

/**
 * Admin Configuration View
 * Wrapper for ConfigPage that provides the view-level integration.
 */
export function AdminConfigView({ apiBase = '' }) {
  // Route messages to the v2 toast host (mounted by AppShell). The legacy
  // useToast() hook exposes no `showToast`, so save/import/export feedback was
  // silently dropped.
  const handleToast = useCallback((message) => {
    if (message) toast(String(message));
  }, []);

  return (
    <div className="view-admin-config">
      <ConfigPage apiBase={apiBase} onToast={handleToast} />
    </div>
  );
}

export default AdminConfigView;
