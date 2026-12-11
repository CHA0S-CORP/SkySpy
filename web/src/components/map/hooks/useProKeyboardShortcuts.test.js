import { renderHook } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { useProKeyboardShortcuts } from './useProKeyboardShortcuts';

vi.mock('../../../utils', () => ({ saveOverlays: vi.fn() }));

function setup(stateOverrides = {}) {
  const actions = {
    setShowConflictVisualization: vi.fn(),
    setRadarRange: vi.fn(),
    setMeasurementPoints: vi.fn(),
    setSelectedAircraft: vi.fn(),
    selectAircraft: vi.fn(),
    setHoverInfo: vi.fn(),
  };
  const state = { panelPinned: false, overlays: {}, ...stateOverrides };
  renderHook(() => useProKeyboardShortcuts({ mapMode: 'pro', state, actions }));
  return actions;
}

const press = (key, init = {}, target = document.body) =>
  target.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, ...init }));

describe('useProKeyboardShortcuts', () => {
  it('fires a plain single-key shortcut', () => {
    const actions = setup();
    press('c');
    expect(actions.setShowConflictVisualization).toHaveBeenCalledTimes(1);
  });

  it('ignores Ctrl/Cmd/Alt chords (copy, find, tab switching)', () => {
    const actions = setup();
    press('c', { metaKey: true });
    press('c', { ctrlKey: true });
    press('1', { metaKey: true });
    press('1', { altKey: true });
    expect(actions.setShowConflictVisualization).not.toHaveBeenCalled();
    expect(actions.setRadarRange).not.toHaveBeenCalled();
  });

  it('ignores keys typed while a <select> is focused', () => {
    const actions = setup();
    const select = document.createElement('select');
    document.body.appendChild(select);
    press('c', {}, select);
    select.remove();
    expect(actions.setShowConflictVisualization).not.toHaveBeenCalled();
  });

  it('Escape deselects through selectAircraft (clears the URL param), unless pinned', () => {
    const actions = setup();
    press('Escape');
    expect(actions.selectAircraft).toHaveBeenCalledWith(null);
    expect(actions.setSelectedAircraft).not.toHaveBeenCalled();

    const pinned = setup({ panelPinned: true });
    press('Escape');
    expect(pinned.selectAircraft).not.toHaveBeenCalled();
  });
});
