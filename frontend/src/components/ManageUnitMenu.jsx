import React from "react";
import { Link, useNavigate } from "react-router";
import { useConfirm } from "material-ui-confirm";
import { Alert, Backdrop, Button, CircularProgress, Divider, ListItemText, Menu, MenuItem } from "@mui/material";
import ArrowDropDownIcon from "@mui/icons-material/ArrowDropDown";
import Snackbar from "./Snackbar";
import { downloadBlob } from "../utils/download";
import { fetchTaskResult, getUnitTaskResult } from "../utils/tasks";

export default function ManageUnitMenu({unit, isActive, onStatusChange, showInventoryActions = false, isLeader}) {
  const navigate = useNavigate();
  const buttonId = React.useId();
  const menuId = React.useId();
  const fileInput = React.useRef(null);
  const [isExporting, setIsExporting] = React.useState(false);
  const [isImporting, setIsImporting] = React.useState(false);
  const [anchorEl, setAnchorEl] = React.useState(null);
  const open = Boolean(anchorEl);
  const confirm = useConfirm();
  const [isRepairing, setIsRepairing] = React.useState(false);
  const [message, showSnackbar] = React.useState("");
  const [isUpdatingStatus, setIsUpdatingStatus] = React.useState(false);

  const handleStatusChange = async () => {
    const nextActive = !isActive;
    setIsUpdatingStatus(true);

    try {
      const response = await fetch(`/api/workers/${encodeURIComponent(unit)}/is_active`, {
        method: "PUT",
        body: JSON.stringify({is_active: Number(nextActive)}),
        headers: {
          'Accept': 'application/json',
          'Content-Type': 'application/json'
        }
      });

      if (!response.ok) {
        let errorMessage = `HTTP ${response.status}`;
        try {
          const payload = await response.json();
          if (payload?.error) {
            errorMessage = payload.error;
          }
        } catch (_error) {
          // use default HTTP status message
        }
        throw new Error(errorMessage);
      }

      onStatusChange(nextActive);
      showSnackbar(`Set ${unit} to ${nextActive ? "active" : "inactive"}.`);
    } catch (error) {
      showSnackbar(`Failed to update ${unit}: ${error.message}`);
    } finally {
      setIsUpdatingStatus(false);
    }
  };

  const handleClick = (event) => {
    setAnchorEl(event.currentTarget);
  };

  const handleClose = () => {
    setAnchorEl(null);
  };

  const handleReboot = () => {
    confirm({
      description: 'Rebooting this Pioreactor will halt all activity and make the Pioreactor inaccessible for a few minutes.',
      title: `Reboot ${unit}?`,
      confirmationText: "Confirm",
      confirmationButtonProps: {color: "primary", variant: "contained"},
      cancellationButtonProps: {color: "secondary"},
    }).then(({ confirmed }) => {
      if (!confirmed) return;
      handleClose();
      fetch(`/api/units/${unit}/system/reboot`, {method: "POST"})
    }).catch(() => {});
  };

  const handleShutdown = () => {
    confirm({
      description: 'Shutting down this Pioreactor will halt all activity and require a power-cycle to bring it back up.',
      title: `Shutdown ${unit}?`,
      confirmationText: "Confirm",
      confirmationButtonProps: {color: "primary", variant: "contained"},
      cancellationButtonProps: {color: "secondary"},
    }).then(({ confirmed }) => {
      if (!confirmed) return;
      handleClose();
      fetch(`/api/units/${unit}/system/shutdown`, {method: "POST"})
    }).catch(() => {});
  };

  const handleRepair = async () => {
    let dialogResult;
    try {
      dialogResult = await confirm({
        description: `Repair file permissions on ${unit} and run a system status check. This does not reboot the Pioreactor or stop running jobs.`,
        title: `Repair system on ${unit}?`,
        confirmationText: "Repair system",
        confirmationButtonProps: {color: "primary", variant: "contained"},
        cancellationButtonProps: {color: "secondary"},
      });
    } catch (_) {
      return;
    }

    if (!dialogResult.confirmed) {
      return;
    }

    handleClose();
    setIsRepairing(true);
    try {
      const payload = await fetchTaskResult(`/api/units/${unit}/system/repair`, {
        fetchOptions: {method: "POST"},
        maxRetries: 300,
        delayMs: 200,
      });
      const repairResult = getUnitTaskResult(payload, unit, `Repair failed on ${unit}.`);
      if (repairResult?.success) {
        showSnackbar(`Repair completed on ${unit}.`);
      } else {
        showSnackbar(`Repair completed with warnings on ${unit}. Check system logs for details.`);
        console.warn("Repair system result:", repairResult);
      }
    } catch (err) {
      console.error('Repair failed:', err);
      showSnackbar(`Repair failed on ${unit}. Please try again.`);
    } finally {
      setIsRepairing(false);
    }
  };

  const handleExport = async () => {
    let dialogResult;
    try {
      dialogResult = await confirm({
        description: 'Export an archive containing this Pioreactor\'s DOT_PIOREACTOR data, including configuration, calibration, estimator, plugin, and other unit data, so you can back up or migrate it.',
        title: `Export system archive from ${unit}?`,
        confirmationText: "Export",
        confirmationButtonProps: {color: "primary", variant: "contained"},
        cancellationButtonProps: {color: "secondary"},
      });
    } catch (_) {
      return;
    }

    if (!dialogResult.confirmed) {
      return;
    }

    handleClose();
    setIsExporting(true);
    try {
      const response = await fetch(`/api/units/${unit}/zipped_dot_pioreactor`);
      if (!response.ok) {
        throw new Error(`HTTP error! Status: ${response.status}`);
      }
      const blob = await response.blob();
      downloadBlob(blob, `${unit}_dot_pioreactor.zip`);
    } catch (err) {
      console.error('Export failed:', err);
      showSnackbar('Export failed. Please try again.');
    } finally {
      setIsExporting(false);
    }
  };

  const handleImport = async (event) => {
    const file = event.target.files && event.target.files[0];
    if (!file) {
      return;
    }

    const formData = new FormData();
    formData.append('archive', file);

    setIsImporting(true);
    try {
      const response = await fetch(`/api/units/${unit}/import_zipped_dot_pioreactor`, {
        method: 'POST',
        body: formData,
      });

      if (!response.ok) {
        let errorMessage = `Import failed with status ${response.status}`;
        try {
          const error = await response.json();
          if (error && error.error) {
            errorMessage = error.error;
          }
        } catch (_) {
        }
        showSnackbar(`${errorMessage}`);
        return;
      }
      showSnackbar(`Import queued on ${unit}. The Pioreactor will reboot after import.`);
    } catch (err) {
      console.error('Import failed:', err);
      showSnackbar('Import failed. Please try again.');
    } finally {
      setIsImporting(false);
      event.target.value = null;
    }
  };

  const handleImportClick = async () => {
    let dialogResult;
    try {
      dialogResult = await confirm({
        description: <><p>Import a previously exported system archive and overwrite this Pioreactor's DOT_PIOREACTOR data (including configuration, calibration, estimator, plugin, and other unit data). The Pioreactor will reboot after the import.</p><p>The name of the Pioreactor you exported from and the name of this Pioreactor must be identical.</p><Alert severity="warning">This will overwrite the existing DOT_PIOREACTOR data on {unit}.</Alert></>,
        title: `Import a system archive into ${unit}?`,
        confirmationText: "Select system archive file",
        confirmationButtonProps: {color: "primary", variant: "contained"},
        cancellationButtonProps: {color: "secondary"},
      });
    } catch (_) {
      return;
    }

    if (!dialogResult.confirmed) {
      return;
    }

    handleClose();
    fileInput.current?.click();
  };

  const handleRemove = () => {
    confirm({
      description: 'Removing this Pioreactor will unassign it from any experiments, halt all activity running, remove shared configuration, and reboot. No experiment data is removed, and unit-local calibration and estimator artifacts remain on the worker.',
      title: `Remove ${unit} from inventory?`,
      confirmationText: "Confirm",
      confirmationButtonProps: {color: "primary", variant: "contained"},
      cancellationButtonProps: {color: "secondary"},
    }).then(({ confirmed }) => {
      if (!confirmed) return;
      fetch(`/api/workers/${unit}`, {method: "DELETE"})
      .then((response) => {
        if (response.ok){
           navigate(0)
        }
      })
    }).catch(() => {});
  };

  return (
    <React.Fragment>
      <Button
        id={buttonId}
        disabled={isUpdatingStatus}
        aria-controls={open ? menuId : undefined}
        aria-haspopup="true"
        aria-expanded={open ? 'true' : undefined}
        onClick={handleClick}
      >
        {isUpdatingStatus ? "Updating..." : "Manage"}<ArrowDropDownIcon/>
      </Button>
      <Menu
        id={menuId}
        anchorEl={anchorEl}
        open={open}
        onClose={handleClose}
        slotProps={{
          list: {
            'aria-labelledby': buttonId,
          },
        }}
      >
        {!showInventoryActions && (
          <MenuItem component={Link} to={`/config/${encodeURIComponent(unit)}`}>Edit configuration</MenuItem>
        )}
        {!showInventoryActions && (
          <MenuItem component={Link} to={`/plugins/${encodeURIComponent(unit)}`}>Manage plugins</MenuItem>
        )}
        {!showInventoryActions && isActive != null && (
          <MenuItem component={Link} to={`/calibrations/${encodeURIComponent(unit)}`}>View calibrations</MenuItem>
        )}
        {!showInventoryActions && <Divider/>}
        {isActive != null && (
          <MenuItem
            divider
            onClick={() => {
              handleClose();
              handleStatusChange();
            }}
          >
            <ListItemText>{isActive ? "Set inactive" : "Set active"}</ListItemText>
          </MenuItem>
        )}
        <MenuItem onClick={handleReboot}>
          <ListItemText>Reboot</ListItemText>
        </MenuItem>
        <MenuItem onClick={handleShutdown}>
          <ListItemText>Shutdown</ListItemText>
        </MenuItem>
        <Divider/>
        <MenuItem onClick={handleRepair}>
          <ListItemText>Repair system</ListItemText>
        </MenuItem>
        {showInventoryActions && <MenuItem onClick={handleExport}>Export system archive</MenuItem>}
        {showInventoryActions && <MenuItem onClick={handleImportClick}>Import system archive</MenuItem>}
        {showInventoryActions && <Divider/>}
        {showInventoryActions && (
          <MenuItem onClick={handleRemove} disabled={isLeader} sx={{color: "secondary.main"}}>Remove</MenuItem>
        )}
      </Menu>
      {showInventoryActions && (
        <input hidden ref={fileInput} type="file" accept="application/zip" onChange={handleImport} />
      )}
      <Snackbar
        open={Boolean(message)}
        onClose={(_, reason) => {
          if (reason !== "clickaway") showSnackbar("");
        }}
        message={message}
        autoHideDuration={2500}
      />
      <Backdrop
        sx={{ color: '#fff', zIndex: (theme) => theme.zIndex.modal + 1 }}
        open={isRepairing || isExporting || isImporting}
      >
        <CircularProgress color="inherit" />
      </Backdrop>
    </React.Fragment>
  );
}
