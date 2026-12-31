(function (root, factory) {
  const api = factory();
  root.DeviceSelection = api;
  if (typeof module !== "undefined") module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  const isControllableDevice = (device) => Boolean(device && device.connectionState === "device");
  const sanitizeSelectedIds = (selectedIds, devices) => Array.from(selectedIds).filter((serial) => (devices || []).some((device) => device.serial === serial && isControllableDevice(device)));
  const getSelectionState = (devices, selectedIds) => {
    const controllable = (devices || []).filter(isControllableDevice);
    const selected = sanitizeSelectedIds(selectedIds, controllable).length;
    return { total: controllable.length, selected, checked: selected > 0 && selected === controllable.length, indeterminate: selected > 0 && selected < controllable.length, disabled: controllable.length === 0 };
  };
  const getSelectedPayload = (devices, selectedIds) => sanitizeSelectedIds(selectedIds, devices);
  const shouldResume = (devices) => (devices || []).length > 0 && (devices || []).every((device) => device.taskState === "paused");
  return { isControllableDevice, sanitizeSelectedIds, getSelectionState, getSelectedPayload, shouldResume };
});
