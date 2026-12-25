import { downloadBlob } from "./utils/download";
import useDocumentTitle from "./hooks/useDocumentTitle";
import PageHeader from "./components/PageHeader";
import { uiColors } from "./theme/colors";
import React, {useCallback, useEffect, useMemo, useRef, useState} from "react";

import Grid from '@mui/material/Grid';
import Card from '@mui/material/Card';
import CardContent from '@mui/material/CardContent';
import FormControl from '@mui/material/FormControl';
import ArrowForwardIcon from "@mui/icons-material/ArrowForward";
import Button from '@mui/material/Button';
import FormLabel from '@mui/material/FormLabel';
import Box from '@mui/material/Box';
import MenuItem from '@mui/material/MenuItem';
import Snackbar from './components/Snackbar';
import ConfigChangeSummary from './components/ConfigChangeSummary';
import ViewportPage from "./components/ViewportPage";
import Select from '@mui/material/Select';
import SaveIcon from '@mui/icons-material/SaveOutlined';
import DownloadIcon from '@mui/icons-material/Download';
import Editor from 'react-simple-code-editor';
import { highlight, languages } from 'prismjs';
import Alert from "@mui/material/Alert";
import 'prismjs/components/prism-ini';

import dayjs from "dayjs";
import { Link, useParams, useNavigate } from 'react-router';
import { textIcon } from "./theme";
import { inventoryPath } from "./utils/url";
import { byUnit, compareNatural } from "./utils/naturalSort";


const CURRENT_VERSION = "__current__";
const SHARED_TARGET = "shared";


function getTargetMetadata(target) {
  if (target === SHARED_TARGET) {
    return {
      fetchUrl: "/api/config/shared",
      saveUrl: "/api/config/shared",
      historyUrl: "/api/config/shared/history",
      successLabel: "shared cluster config",
    };
  }

  return {
    fetchUrl: `/api/config/units/${target}/specific`,
    saveUrl: `/api/config/units/${target}/specific`,
    historyUrl: `/api/config/units/${target}/specific/history`,
    successLabel: `${target} unit config`,
  };
}


function getWorkerReachabilityMessage(target, fallbackMessage) {
  if (target !== SHARED_TARGET) {
    return "Could not reach this Pioreactor.";
  }

  return fallbackMessage;
}


function EditableCodeDiv() {
  const { pioreactorUnit } = useParams();
  const navigate = useNavigate();
  const selectedTarget = pioreactorUnit || SHARED_TARGET;

  const [state, setState] = useState({
    code: null,
    currentCode: "",
    openSnackbar: false,
    snackbarMsg: "",
    saving: false,
    historicalConfigs: [],
    historyErrorMsg: "",
    selectedVersion: CURRENT_VERSION,
    errorMsg: "",
    isError: false,
    availableTargets: [{ name: "Shared cluster config", value: SHARED_TARGET }],
  });

  const loadRequestId = useRef(0);
  const currentTargetRef = useRef(selectedTarget);
  const displayedSelectedTarget = state.availableTargets.some((entry) => entry.value === selectedTarget)
    ? selectedTarget
    : SHARED_TARGET;

  useEffect(() => {
    currentTargetRef.current = selectedTarget;
  }, [selectedTarget]);

  const loadConfigAndHistory = useCallback(async (target) => {
    const requestId = ++loadRequestId.current;
    const { fetchUrl, historyUrl } = getTargetMetadata(target);

    setState(prev => ({
      ...prev,
      historicalConfigs: [],
      historyErrorMsg: "",
      selectedVersion: CURRENT_VERSION,
    }));

    // History must not delay displaying or saving the current config.
    async function loadHistory() {
      try {
        const response = await fetch(historyUrl);
        if (!response.ok) {
          throw new Error("Failed to load config history.");
        }
        const historicalConfigs = await response.json();
        if (requestId !== loadRequestId.current) {
          return;
        }
        setState(prev => ({ ...prev, historicalConfigs }));
      } catch (err) {
        if (requestId !== loadRequestId.current) {
          return;
        }
        setState(prev => ({
          ...prev,
          historyErrorMsg: "Could not load config history. Reload the page to retry.",
        }));
        console.error("Failed to fetch config history:", err);
      }
    }

    loadHistory();

    try {
      const configResponse = await fetch(fetchUrl);
      if (!configResponse.ok) {
        throw new Error(getWorkerReachabilityMessage(target, "Failed to load config data."));
      }

      const text = await configResponse.text();

      if (requestId !== loadRequestId.current) {
        return;
      }

      setState(prev => ({
        ...prev,
        code: text,
        currentCode: text,
        selectedVersion: CURRENT_VERSION,
        isError: false,
        errorMsg: "",
      }));
    } catch (err) {
      if (requestId !== loadRequestId.current) {
        return;
      }
      setState(prev => ({
        ...prev,
        code: "",
        currentCode: "",
        selectedVersion: CURRENT_VERSION,
        errorMsg: getWorkerReachabilityMessage(target, "Failed to load config."),
        isError: true,
      }));
      console.error("Failed to fetch config:", err);
    }
  }, []);

  const saveCurrentCode = async () => {
    const targetAtSave = selectedTarget;
    const { saveUrl, successLabel } = getTargetMetadata(targetAtSave);

    setState(prev => ({ ...prev, saving: true, isError: false }));

    try {
      const res = await fetch(saveUrl, {
        method: "PUT",
        body: JSON.stringify({ code: state.code }),
        headers: {
          'Accept': 'application/json',
          'Content-Type': 'application/json'
        }
      });

      if (res.ok) {
        if (currentTargetRef.current === targetAtSave) {
          await loadConfigAndHistory(targetAtSave);
        }
        setState(prev => ({
          ...prev,
          snackbarMsg: `Success: ${successLabel} saved.`,
          openSnackbar: true,
          isError: false
        }));
        return;
      }

      const parsedJson = await res.json();
      setState(prev => ({
        ...prev,
        errorMsg: parsedJson.error || getWorkerReachabilityMessage(targetAtSave, "Save failed."),
        isError: true,
      }));
    } catch (err) {
      setState(prev => ({
        ...prev,
        errorMsg: getWorkerReachabilityMessage(targetAtSave, "Save failed. Please retry."),
        isError: true,
      }));
      console.error("Error saving config:", err);
    } finally {
      setState(prev => ({ ...prev, saving: false }));
    }
  };

  useEffect(() => {
    loadConfigAndHistory(selectedTarget);

    return () => {
      loadRequestId.current += 1;
    };
  }, [loadConfigAndHistory, selectedTarget]);

  useEffect(() => {
    let ignore = false;

    async function getUnits() {
      try {
        const response = await fetch("/api/units");
        const json = await response.json();

        if (ignore) {
          return;
        }

        const unitTargets = json
          .map(byUnit)
          .sort(compareNatural)
          .map((unit) => ({ name: `${unit} unit config`, value: unit }));

        setState(prev => {
          const targets = [{ name: "Shared cluster config", value: SHARED_TARGET }, ...unitTargets];
          const hasSelectedTarget = targets.some((entry) => entry.value === selectedTarget);

          if (!hasSelectedTarget && selectedTarget !== SHARED_TARGET) {
            targets.push({ name: `${selectedTarget} unit config`, value: selectedTarget });
          }

          return {
            ...prev,
            availableTargets: targets,
          };
        });
      } catch (err) {
        console.error("Failed to fetch unit list:", err);
      }
    }

    getUnits();

    return () => {
      ignore = true;
    };
  }, [selectedTarget]);

  const onSelectionChange = (e) => {
    const target = e.target.value;
    setState(prev => ({
      ...prev,
      code: "Loading...",
      currentCode: "",
      isError: false,
      errorMsg: "",
      selectedVersion: CURRENT_VERSION,
    }));

    if (target === SHARED_TARGET) {
      navigate("/config");
    } else {
      navigate(`/config/${target}`);
    }
  };

  const onSelectionHistoricalChange = (e) => {
    const version = e.target.value;

    if (version === CURRENT_VERSION) {
      setState(prev => ({
        ...prev,
        code: prev.currentCode,
        selectedVersion: CURRENT_VERSION,
      }));
      return;
    }

    const configBlob = state.historicalConfigs.find((config) => config.timestamp === version);
    if (!configBlob) {
      return;
    }

    setState(prev => ({
      ...prev,
      code: configBlob.data,
      selectedVersion: version,
    }));
  };

  const onTextChange = (code) => {
    setState(prev => ({ ...prev, code: code }));
  };

  const cancelChanges = () => {
    document.activeElement?.blur();
    setState(prev => ({
      ...prev,
      code: prev.currentCode,
      selectedVersion: CURRENT_VERSION,
      isError: false,
      errorMsg: "",
    }));
  };

  const handleSnackbarClose = () => {
    setState(prev => ({ ...prev, openSnackbar: false }));
  };

  const versionOptions = useMemo(() => {
    return [{ label: "Current", value: CURRENT_VERSION }, ...state.historicalConfigs.map((configBlob) => ({
      label: dayjs(configBlob.timestamp).format("MMM DD, YYYY [at] hh:mm a"),
      value: configBlob.timestamp,
    }))];
  }, [state.historicalConfigs]);

  const isCodeLoaded = state.code !== null && state.code !== "Loading...";
  const hasUnsavedChanges = isCodeLoaded && state.code !== state.currentCode;

  return (
    <React.Fragment>
      <Box sx={{ m: "10px", display: "flex", flexWrap: "wrap", gap: 1, justifyContent: "space-between" }}>
        <FormControl>
          <div>
            <FormLabel id="configTargetSelect" sx={{mr: 1}}>Config:</FormLabel>
            <Select
              labelId="configTargetSelect"
              variant="standard"
              value={displayedSelectedTarget}
              onChange={onSelectionChange}
            >
              {state.availableTargets.map((target) => (
                <MenuItem key={target.value} value={target.value}>{target.name}</MenuItem>
              ))}
            </Select>
            {displayedSelectedTarget !== SHARED_TARGET && !hasUnsavedChanges && (
              <Button component={Link} to={inventoryPath(displayedSelectedTarget)} sx={{ml: 1}}>
                System and hardware <ArrowForwardIcon fontSize="small" sx={textIcon} />
              </Button>
            )}
          </div>
        </FormControl>
        <FormControl sx={{ mr: "20px" }}>
          <div>
            <FormLabel id="historicalConfigSelect"  sx={{mr: 1}}>Version:</FormLabel>
            <Select
              labelId="historicalConfigSelect"
              variant="standard"
              value={state.selectedVersion}
              displayEmpty={true}
              disabled={!isCodeLoaded || state.saving}
              onChange={onSelectionHistoricalChange}
            >
              {versionOptions.map((version) => (
                <MenuItem key={version.value} value={version.value}>{version.label}</MenuItem>
              ))}
            </Select>
          </div>
        </FormControl>
      </Box>

      <Box sx={{ p: "10px", flex: 1, minHeight: 0, display: "flex", flexDirection: { xs: "column", lg: "row" }, gap: 2 }}>
          <Box sx={{
            tabSize: "4ch",
            border: `1px solid ${uiColors.border}`,
            position: "relative",
            borderRadius: "4px",
            flex: { xs: 1, lg: 2 },
            minWidth: 0,
            minHeight: 200,
            overflow: "auto",
          }}>
            {(state.code !== null) &&
              <Editor
                value={state.code}
                onValueChange={onTextChange}
                highlight={(code) => highlight(code, languages.ini)}
                padding={10}
                style={{
                  fontSize: "14px",
                  fontFamily: 'monospace',
                  backgroundColor: uiColors.surface,
                  borderRadius: "3px",
                  minHeight: "100%"
                }}
              />
            }
          </Box>
        {hasUnsavedChanges &&
          <Box sx={{ flex: { xs: "0 1 auto", lg: 1 }, maxHeight: { xs: "40%", lg: "none" }, minWidth: 0, overflow: "auto" }}>
            <ConfigChangeSummary savedCode={state.currentCode} code={state.code} />
          </Box>
        }
      </Box>
      <Box sx={{ display: "flex", justifyContent: "space-between" }}>
        <div>
          <Button
            sx={{ m: "5px 12px 5px 12px" }}
            color="primary"
            variant="contained"
            onClick={saveCurrentCode}
            disabled={!hasUnsavedChanges || state.saving}
            loading={state.saving}
            loadingPosition="end"
            endIcon={<SaveIcon />}
          >
            {state.selectedVersion === CURRENT_VERSION ? "Save" : "Revert"}
          </Button>
          {hasUnsavedChanges &&
            <Button color="secondary" onClick={cancelChanges} disabled={state.saving}>
              Cancel
            </Button>
          }
          <Box sx={{ ml: 1, my: 1 }}>{state.isError ? <Alert severity="error">{state.errorMsg}</Alert> : ""}</Box>
          {state.historyErrorMsg && <Alert severity="error" sx={{ ml: 1, my: 1 }}>{state.historyErrorMsg}</Alert>}
        </div>
      </Box>
      <Snackbar
        open={state.openSnackbar}
        onClose={handleSnackbarClose}
        message={state.snackbarMsg}
        autoHideDuration={2500}
        key={"edit-config-snackbar"}
      />
    </React.Fragment>
  );
}


function EditConfigContainer(){
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState("");

  const handleDownloadConfigurations = async () => {
    setDownloading(true);
    setDownloadError("");

    try {
      const response = await fetch("/api/config/zipped");
      if (!response.ok) {
        throw new Error(`HTTP error! Status: ${response.status}`);
      }

      const blob = await response.blob();
      downloadBlob(blob, "configuration_inis.zip");
    } catch (error) {
      console.error("Configuration download failed:", error);
      setDownloadError("Could not download configurations. Check that the Pioreactors are online and try again.");
    } finally {
      setDownloading(false);
    }
  };

  return(
    <ViewportPage>
      <PageHeader
        title="Configuration"
        actions={(
          <Button
            sx={{  mr: "0px" }}
            color="primary"
            onClick={handleDownloadConfigurations}
            loading={downloading}
          >
            <DownloadIcon fontSize="small" sx={textIcon} />
            Download all configurations
          </Button>
        )}
      />

      {downloadError && <Alert severity="error" sx={{ mb: 2 }}>{downloadError}</Alert>}

      <Card sx={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
        <CardContent sx={{ p: 1, flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
          <EditableCodeDiv/>
        </CardContent>
      </Card>
      <Box component="p" sx={{ textAlign: "center", mt: 2, mb: 0 }}>Learn more about Pioreactor  <a href="https://docs.pioreactor.com/user-guide/configuration" target="_blank" rel="noopener noreferrer">configuration</a>.</Box>
    </ViewportPage>
)}


function EditConfig(props) {
    useDocumentTitle(props.title);
    return (
      <Grid container spacing={2} >
        <Grid
          size={{
            md: 12,
            xs: 12
          }}>
           <EditConfigContainer/>
        </Grid>
      </Grid>
    );
}

export default EditConfig;
