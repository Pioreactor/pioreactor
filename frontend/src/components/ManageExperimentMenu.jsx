import { experimentPathSegment } from "../utils/url";
import React from "react";

import MenuItem from "@mui/material/MenuItem";
import Menu from "@mui/material/Menu";
import Button from "@mui/material/Button";
import Backdrop from "@mui/material/Backdrop";
import CircularProgress from "@mui/material/CircularProgress";
import ListItemText from "@mui/material/ListItemText";
import ArrowDropDownIcon from '@mui/icons-material/ArrowDropDown';
import { useNavigate } from 'react-router';
import { useConfirm } from 'material-ui-confirm';
import { useExperiment } from '../providers/ExperimentContext';
import Divider from '@mui/material/Divider';
import ExperimentMetadataDialog from "./ExperimentMetadataDialog";
import { fetchTaskResult, TaskPollingTimeoutError } from "../utils/tasks";
import Snackbar from "./Snackbar";


export default function ManageExperimentMenu({experiment}){
  const [anchorEl, setAnchorEl] = React.useState(null);
  const [isEditDialogOpen, setIsEditDialogOpen] = React.useState(false);
  const [isSaving, setIsSaving] = React.useState(false);
  const [isDeleting, setIsDeleting] = React.useState(false);
  const [errorMessage, setErrorMessage] = React.useState("");
  const [snackbarOpen, setSnackbarOpen] = React.useState(false);
  const [snackbarMessage, setSnackbarMessage] = React.useState("");
  const open = Boolean(anchorEl);
  const confirm = useConfirm();
  const navigate = useNavigate();
  const {experimentMetadata, updateExperiment, allExperiments, setAllExperiments} = useExperiment()

  const handleClick = (event) => {
    setAnchorEl(event.currentTarget);
  };
  const handleClose = () => {
    setAnchorEl(null);
  };

  const showSnackbar = (message) => {
    setSnackbarMessage(message);
    setSnackbarOpen(true);
  };

  const handleSnackbarClose = (_event, reason) => {
    if (reason === "clickaway") {
      return;
    }
    setSnackbarOpen(false);
  };

  const currentExperiment = React.useMemo(() => {
    return (
      allExperiments.find((candidate) => candidate.experiment === experiment) ||
      (experimentMetadata.experiment === experiment ? experimentMetadata : null) ||
      { experiment, description: "", tags: [] }
    );
  }, [allExperiments, experiment, experimentMetadata]);

  const allTagOptions = React.useMemo(() => {
    return [...new Set(
      allExperiments.flatMap((candidate) => (Array.isArray(candidate.tags) ? candidate.tags : [])),
    )].sort((left, right) => left.localeCompare(right));
  }, [allExperiments]);

  const handleOpenEditDialog = () => {
    handleClose();
    setErrorMessage("");
    setIsEditDialogOpen(true);
  };

  const handleCloseEditDialog = () => {
    if (isSaving) {
      return;
    }

    setErrorMessage("");
    setIsEditDialogOpen(false);
  };

  const handleSaveExperimentMetadata = async (updatedExperiment) => {
    setIsSaving(true);
    setErrorMessage("");

    try {
      const response = await fetch(`/api/experiments/${experimentPathSegment(updatedExperiment.experiment)}`, {
        method: "PATCH",
        body: JSON.stringify({
          description: updatedExperiment.description,
          tags: updatedExperiment.tags,
          started_at: updatedExperiment.started_at,
        }),
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
        },
      });

      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        throw new Error(payload?.error || "Failed to update experiment metadata.");
      }

      const savedExperiment = await response.json();
      updateExperiment(savedExperiment);
      setIsEditDialogOpen(false);
    } catch (error) {
      console.error("Failed to save experiment metadata:", error);
      setErrorMessage(error.message || "Failed to update experiment metadata.");
    } finally {
      setIsSaving(false);
    }
  };

  const handleEndExperiment = () => {
    confirm({
      description: 'This will stop any running activities in assigned Pioreactors, and unassign all Pioreactors from this experiment.',
      title: "End experiment?",
      confirmationText: "Confirm",
      confirmationButtonProps: {color: "primary", variant: "contained"},
      cancellationButtonProps: {color: "secondary"},

      }).then(async ({ confirmed }) => {
        if (!confirmed) return;
        await fetch(`/api/experiments/${experimentPathSegment(experiment)}/workers`, {method: "DELETE"});
        // DELETEing will also stop all activity.
        navigate(0);
      }).catch(() => {});

  };

  const handleDeleteExperiment = async () => {
    let dialogResult;
    try {
      dialogResult = await confirm({
        description: 'This will permanently delete experiment data, stop Pioreactor activity, and unassign Pioreactors. This may take a while if your database is larger, too.',
        title: "Delete experiment?",
        confirmationText: "Confirm",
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
    setIsDeleting(true);
    try {
      await fetchTaskResult(`/api/experiments/${experimentPathSegment(experiment)}`, {
        fetchOptions: {method: "DELETE"},
        maxRetries: 600,
        delayMs: 200,
      });
      updateExperiment(allExperiments.find((em) => em.experiment !== experiment));
      setAllExperiments(allExperiments.filter((em) => em.experiment !== experiment));
      showSnackbar(`Deleted experiment ${experiment}.`);
    } catch (error) {
      console.error("Failed to delete experiment:", error);
      showSnackbar(error instanceof TaskPollingTimeoutError
        ? `Deletion of ${experiment} may still be running. Refresh shortly to check whether it completed.`
        : `Could not delete ${experiment}: ${error.message}`);
    } finally {
      setIsDeleting(false);
    }
  };

  return (
    <div>
      <Button
        aria-controls={open ? 'basic-menu' : undefined}
        aria-haspopup="true"
        aria-expanded={open ? 'true' : undefined}
        onClick={handleClick}
      >
        Manage experiment <ArrowDropDownIcon/>
      </Button>
      <Menu
        id="manage-exp"
        anchorEl={anchorEl}
        open={open}
        onClose={handleClose}
        slotProps={{
          list: {
            'aria-labelledby': 'basic-button',
          },
        }}
      >
        <MenuItem onClick={handleOpenEditDialog}>
          <ListItemText>Edit details</ListItemText>
        </MenuItem>
        <MenuItem onClick={handleEndExperiment}>
          <ListItemText>End experiment</ListItemText>
        </MenuItem>
        <Divider />
        <MenuItem color="secondary" disabled={allExperiments.length <= 1} onClick={handleDeleteExperiment}>
          <ListItemText slotProps={{ primary: { sx: { color: 'secondary.main' } } }}>Delete experiment</ListItemText>
        </MenuItem>
      </Menu>
      <ExperimentMetadataDialog
        experiment={currentExperiment}
        open={isEditDialogOpen}
        onClose={handleCloseEditDialog}
        onSave={handleSaveExperimentMetadata}
        allTagOptions={allTagOptions}
        isSaving={isSaving}
        errorMessage={errorMessage}
      />
      <Backdrop
        sx={{ color: '#fff', zIndex: (theme) => theme.zIndex.modal + 1 }}
        open={isDeleting}
      >
        <CircularProgress color="inherit" />
      </Backdrop>
      <Snackbar
        open={snackbarOpen}
        message={snackbarMessage}
        onClose={handleSnackbarClose}
      />
    </div>
  );
}
