import { downloadBlob } from "./utils/download";
import useDocumentTitle from "./hooks/useDocumentTitle";
import LoadingState from "./components/LoadingState";
import PageHeader from "./components/PageHeader";
import { uiColors } from "./theme/colors";
import React from "react";
import { Link, Navigate, useLocation, useParams } from "react-router";
import { ZebraTableRow } from "./components/TableRows";
import { experimentPathSegment, inventoryPath } from "./utils/url";

import CircularProgress from '@mui/material/CircularProgress';
import { useMQTT } from './providers/MQTTContext';
import { useConfirm } from 'material-ui-confirm';
import Button from '@mui/material/Button';
import Tooltip from '@mui/material/Tooltip';
import Backdrop from '@mui/material/Backdrop';
import MoreVertIcon from '@mui/icons-material/MoreVert';
import Grid from '@mui/material/Grid';
import Divider from '@mui/material/Divider';
import Card from '@mui/material/Card';
import CardContent from '@mui/material/CardContent';
import CardActions from '@mui/material/CardActions';
import List from '@mui/material/List';
import LinearProgress, { linearProgressClasses } from '@mui/material/LinearProgress';
import { Typography } from '@mui/material';
import Box from '@mui/material/Box';
import { Table, TableBody, TableCell, TableContainer, TableHead, TableRow, IconButton, Menu, MenuItem } from '@mui/material';
import LogTableByUnit from './components/LogTableByUnit';
import PumpInventory from './components/PumpInventory';
import UsbDriveCard from './components/UsbDriveCard';
import { fetchTaskResult, getUnitTaskResult } from "./utils/tasks";
import { lostRed, readyGreen, inactiveGrey } from "./utils/color";

import {
  ListItem,
  ListItemIcon,
  ListItemText,
  ListItemButton,
} from '@mui/material';
import FolderOutlinedIcon from '@mui/icons-material/FolderOutlined';
import InsertDriveFileOutlinedIcon from '@mui/icons-material/InsertDriveFileOutlined';
import ArrowBackIcon from '@mui/icons-material/ArrowBack';
import DownloadIcon from '@mui/icons-material/Download';
import UploadIcon from '@mui/icons-material/Upload';
import { styled } from '@mui/material/styles';
import useCameraResource from "./hooks/useCameraResource";
import useAvailableModels from "./hooks/useAvailableModels";
import WorkerModelSelect from "./components/WorkerModelSelect";
import PioreactorIconWithModel, { modelBadgeContent } from "./components/PioreactorIconWithModel";
import IdentifyButton from "./components/IdentifyButton";
import WorkerSelfTest from "./components/WorkerSelfTest";
import ManageUnitMenu from "./components/ManageUnitMenu";
import { getIndicatorDotColor, getIndicatorLabel } from "./utils/unitStatus";
import Alert from '@mui/material/Alert';
import { textIcon } from "./theme";


const stateDisplay = {
  "ready":         {display: "On", color: readyGreen, backgroundColor: uiColors.readyBackground},
  "disconnected":  {display: "Off", color: lostRed, backgroundColor: uiColors.lostBackground},
}


function StateTypography({ state }) {
  const style = {
    color: stateDisplay[state].color,
    px: "9px",
    py: "1px",
    borderRadius: "16px",
    backgroundColor: stateDisplay[state].backgroundColor,
    display: "inline-flex",
    alignItems: "center",
    justifyContent: "center",
    lineHeight: 1.3,
    whiteSpace: "nowrap",
    fontWeight: 500,
    fontSize: "0.8125rem",
    verticalAlign: "middle",
  };

  return (
    <Typography component="span" sx={style}>
      {stateDisplay[state].display}
    </Typography>
  );
}

function RestartJobMenu({ jobName, onRestart, isRestarting }) {
  const [anchorEl, setAnchorEl] = React.useState(null);
  const menuOpen = Boolean(anchorEl);

  const handleClose = () => {
    setAnchorEl(null);
  };

  return (
    <React.Fragment>
      <span>
        <IconButton
          color="primary"
          size="small"
          aria-label={`More actions for ${jobName}`}
          disabled={isRestarting}
          onClick={(event) => setAnchorEl(event.currentTarget)}
        >
          <MoreVertIcon fontSize="small" />
        </IconButton>
      </span>
      <Menu anchorEl={anchorEl} open={menuOpen} onClose={handleClose}>
        <MenuItem
          onClick={() => {
            handleClose();
            onRestart(jobName);
          }}
        >
          Restart
        </MenuItem>
      </Menu>
    </React.Fragment>
  );
}


const Path = styled(Box)(({ theme }) => ({
  display: 'inline-block',
  fontFamily: 'monospace',
  backgroundColor: uiColors.subtleBackground,
  padding: theme.spacing(1),
  paddingLeft: theme.spacing(2),
  paddingRight: theme.spacing(2),
  borderRadius: theme.shape.borderRadius,
  color: uiColors.text,
  marginLeft: theme.spacing(0),
  marginTop: theme.spacing(2),
}));

const FileDir = styled(Box)(() => ({
  fontFamily: 'monospace',
  color: uiColors.text,
}));

const BorderLinearProgress = styled(LinearProgress, {
  shouldForwardProp: (prop) => prop !== "isLowSpace",
})(({ theme, isLowSpace }) => ({
  height: 10,
  borderRadius: 5,
  [`&.${linearProgressClasses.colorPrimary}`]: {
    backgroundColor: uiColors.codeBackground,
  },
  [`& .${linearProgressClasses.bar}`]: {
    borderRadius: 5,
    backgroundColor: isLowSpace ? theme.palette.error.light : theme.palette.primary.light,
  },
}));


function PathViewer({ path }) {
  return (
    <Path>
      {path || '/'}
    </Path>
  );
}

function FileDirViewer({ filedir }) {
  return (
    <FileDir>
      {filedir}
    </FileDir>
  );
}

function DirectoryNavigatorCard({unit, isLeader}) {
  const api = isLeader ? "/unit_api" : `/api/units/${encodeURIComponent(unit)}`;
  const [error, setError] = React.useState(null);
  const [isExporting, setIsExporting] = React.useState(false);
  const [currentPath, setCurrentPath] = React.useState('');
  const [dirs, setDirs] = React.useState([]);
  const [files, setFiles] = React.useState([]);
  const [loading, setLoading] = React.useState(true);
  const directoryUrl = `${api}/system/path/${currentPath.split('/').map(encodeURIComponent).join('/')}`;
  const [isImporting, setIsImporting] = React.useState(false);
  const confirm = useConfirm();
  const fileInputRef = React.useRef(null);

  const handleExport = async () => {
    setIsExporting(true);
    setError(null);
    try {
      const response = await fetch(`${api}/zipped_dot_pioreactor`);
      if (!response.ok) {
        throw new Error(`HTTP error! Status: ${response.status}`);
      }
      const blob = await response.blob();
      downloadBlob(blob, `${unit}_dot_pioreactor.zip`);
    } catch {
      setError(`Could not export the system archive from ${unit}. Check the system logs and retry.`);
    } finally {
      setIsExporting(false);
    }
  };

  const handleImport = async (event) => {
    const input = event.target;
    const file = input.files && input.files[0];
    if (!file) {
      input.value = null;
      return;
    }

    const formData = new FormData();
    formData.append('archive', file);

    setIsImporting(true);
    try {
      const response = await fetch(`${api}/import_zipped_dot_pioreactor`, {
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
        window.alert(errorMessage);
        return;
      }

      window.alert(`Import queued on ${unit}. The Pioreactor will reboot after import.`);
    } catch (err) {
      console.error('Import failed:', err);
      window.alert('Import failed. Please try again.');
    } finally {
      setIsImporting(false);
      input.value = null;
    }
  };

  const handleImportClick = async () => {
    try {
      const { confirmed } = await confirm({
        description: <><p>Import a previously exported system archive and overwrite this Pioreactor's DOT_PIOREACTOR data (including configuration, calibration, estimator, plugin, and other unit data). The Pioreactor will reboot after the import.</p><p>The name of the Pioreactor you exported from and the name of this Pioreactor must be identical.</p><Alert severity="warning">This will overwrite the existing DOT_PIOREACTOR data on {unit}.</Alert></>,
        title: `Import a system archive into ${unit}?`,
        confirmationText: "Select system archive file",
        confirmationButtonProps: {color: "primary", variant: "contained"},
        cancellationButtonProps: {color: "secondary"},
      });
      if (!confirmed) return;
    } catch (_) {
      return;
    }

    if (fileInputRef.current) {
      fileInputRef.current.click();
    }
  };

  React.useEffect(() => {
    let ignore = false;
    async function loadDirectory() {
      setLoading(true);
      setError(null);
      setDirs([]);
      setFiles([]);
      try {
        const response = await fetch(directoryUrl);
        if (!response.ok) {
          const message = response.status === 403
            ? `File access denied on ${unit}. Check the unit’s file permissions and DISALLOW_UI_FILE_SYSTEM setting.`
            : `Could not load this directory on ${unit}. Check the connection and retry.`;
          if (!ignore) setError(message);
          return;
        }
        const data = await response.json();
        if (!ignore) {
          setDirs(data.dirs);
          setFiles(data.files);
        }
      } catch {
        if (!ignore) setError(`Could not load this directory on ${unit}. Check the connection and retry.`);
      } finally {
        if (!ignore) setLoading(false);
      }
    }
    loadDirectory();
    return () => { ignore = true; };
  }, [directoryUrl, unit]);

  const handleDirClick = (dirName) => {
    // Navigate deeper into the directory tree
    setCurrentPath((prev) => (prev ? `${prev}/${dirName}` : dirName));
  };

  const handleGoUp = () => {
    // Go up one directory
    setCurrentPath((prev) => {
      if (!prev) return '';
      const parts = prev.split('/');
      parts.pop();
      return parts.join('/');
    });
  };

  return (
    <Card sx={{minHeight: "300px"}}>
      <CardContent sx={{p:2}}>
        <Typography variant="h6" component="h2">
          System file browser
        </Typography>
        <Box sx={{maxHeight: "450px", overflowY: "scroll"}}>
          <PathViewer path=
          {
          currentPath
            ? `~/.pioreactor/${currentPath}`
            : `~/.pioreactor/`
           }
          />

        {error && <Alert severity="error">{error}</Alert>}
        {loading && <LoadingState label="Loading directory" />}
        {!loading && (
          <List dense={true}>

              <ListItem disablePadding>
                <ListItemButton disabled={!currentPath} onClick={handleGoUp}>
                <ListItemIcon>
                  <ArrowBackIcon />
                </ListItemIcon>
                <ListItemText primary="Parent directory" />
                </ListItemButton>
              </ListItem>

            {/* Directories */}
            {dirs.map((dir) => (
              <ListItem key={dir} disablePadding>
                <ListItemButton onClick={() => handleDirClick(dir)}>
                <ListItemIcon>
                  <FolderOutlinedIcon />
                </ListItemIcon>
                <ListItemText primary={<FileDirViewer filedir={dir}/> } />
                </ListItemButton>
              </ListItem>
            ))}

            {/* Files */}
            {files.map((file) => (
              <ListItem key={file} disablePadding>
                <ListItemButton
                  component="a"
                  href={`${directoryUrl}${currentPath ? "/" : ""}${encodeURIComponent(file)}`}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                <ListItemIcon>
                  <InsertDriveFileOutlinedIcon />
                </ListItemIcon>
                <ListItemText primary={<FileDirViewer filedir={file}/> } />
                </ListItemButton>
              </ListItem>
            ))}

            {!error && dirs.length === 0 && files.length === 0 && (
              <ListItem>
                <ListItemText
                  primary={
                    <Typography variant="body2" component="p" color="textSecondary">
                      Directory is empty.
                    </Typography>
                  }
                />
              </ListItem>
            )}
          </List>
        )}
        </Box>
        <Divider sx={{my: "5px"}} />
      </CardContent>
      <CardActions sx={{ display: 'flex', justifyContent: 'flex-end', flexWrap: 'wrap', mr: 2}}>
        <Button
          size="small"
          onClick={handleExport}
          disabled={isExporting || isImporting}
        >
          {isExporting ? <CircularProgress size={16} sx={textIcon} /> : <DownloadIcon fontSize="small" sx={textIcon} />}
          {isExporting ? "Exporting..." : "Export system archive"}
        </Button>
        <Button
          size="small"
          disabled={isImporting || isExporting}
          onClick={handleImportClick}
        >
          <UploadIcon fontSize="small" sx={textIcon} /> Import system archive
        </Button>
      </CardActions>
      <Box
        component="input"
        type="file"
        accept="application/zip"
        ref={fileInputRef}
        sx={{display: 'none'}}
        onChange={handleImport}
      />
      <Backdrop
        sx={{ color: '#fff', zIndex: (theme) => theme.zIndex.modal + 1 }}
        open={isImporting}
      >
        <CircularProgress color="inherit" />
      </Backdrop>
    </Card>
  );
}



async function readUnit(unit, isLeader, path) {
  if (isLeader) {
    const response = await fetch(`/unit_api/${path}`);
    if (!response.ok) throw new Error(response.statusText);
    return response.json();
  }
  const payload = await fetchTaskResult(`/api/units/${unit}/${path}`);
  return getUnitTaskResult(payload, unit);
}

function DetailsTable({children}) {
  return (
    <TableContainer>
      <Table size="small" sx={{
        borderCollapse: "separate",
        borderSpacing: "5px",
        tableLayout: {xs: "fixed", sm: "auto"},
        "& .MuiTableCell-root": {border: 0, p: "1px", fontSize: "0.90rem", lineHeight: "normal"},
        "& th.MuiTableCell-root": {width: {xs: 132, sm: "1%"}, minWidth: {sm: 168}, pr: {sm: 2}, whiteSpace: {sm: "nowrap"}},
        "& code": {bgcolor: uiColors.codeBackground, px: "4px", py: "1px", overflowWrap: "anywhere"},
      }}>
        <TableBody>{children}</TableBody>
      </Table>
    </TableContainer>
  );
}

function DetailRow({label, children}) {
  return (
    <TableRow>
      <TableCell component="th" scope="row">{label}</TableCell>
      <TableCell>{children}</TableCell>
    </TableRow>
  );
}

function UnitCard({unit, isLeader, versions, setVersions, children}) {
  const {client, subscribeToTopic, unsubscribeFromTopic} = useMQTT();
  const [state, setState] = React.useState(null)
  const [ipv4, setIpv4] = React.useState(null)
  const [WLANaddress, setWLANaddress] = React.useState(null)
  const [ETHAddress, setETHAddress] = React.useState(null)


  React.useEffect(() => {
    let isActive = true;

    readUnit(unit, isLeader, "system/ipv4")
      .then((data) => {
        if (isActive) {
          setIpv4(data.ipv4_address || null);
        }
      })
      .catch((error) => {
        console.error(error);
      });

    return () => {
      isActive = false;
    };
  }, [unit, isLeader]);


  React.useEffect(() => {
    if (!client) {
      return undefined;
    }
    const onMonitorData = (topic, message) => {
      if (!message || !topic) return;

      const setting = topic.toString().split('/').pop()
      switch (setting) {
        case "$state":
          setState(message.toString());
          break;
        case "versions":
          if (message.toString()){
            setVersions(JSON.parse(message.toString()));
          } else {
            setVersions({})
          }
          break;
        case "ipv4":
          setIpv4(message.toString());
          break;
        case "wlan_mac_address":
          setWLANaddress(message.toString());
          break;
        case "eth_mac_address":
          setETHAddress(message.toString());
          break;
        default:
          break;
      }
    }

    const topic = `pioreactor/${unit}/$experiment/monitor/+`;
    subscribeToTopic(topic, onMonitorData, "InventoryUnit");
    return () => {
      unsubscribeFromTopic(topic, "InventoryUnit");
    };
  }, [client, subscribeToTopic, unsubscribeFromTopic, unit, setVersions]);

  const indicatorDotColor = getIndicatorDotColor(state);
  const indicatorDotShadow = 2;
  const indicatorLabel = getIndicatorLabel(state, true);

  return (
    <Card sx={{ minWidth: 275 }}>
      <CardContent sx={{pb: 0}}>

        <Box sx={{display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap"}}>
          <Typography variant="h6" component="h2">System</Typography>
          <Tooltip title={indicatorLabel} placement="top">
            <div>
              <div className="indicator-dot" style={{boxShadow: `0 0 ${indicatorDotShadow}px ${indicatorDotColor}, inset 0 0 12px ${indicatorDotColor}`}}/>
            </div>
          </Tooltip>
          {state !== null && <Typography variant="body2" color="text.secondary">{indicatorLabel}</Typography>}
        </Box>

        <Divider sx={{my: "5px"}} />

        <DetailsTable>
          {[
            ["Software version", versions.app],
            ["IPv4", ipv4],
            ["Raspberry Pi", versions.rpi_machine],
            ["WLAN MAC", WLANaddress],
            ["Ethernet MAC", ETHAddress],
          ].map(([label, value]) => (
            <DetailRow key={label} label={label}><code>{value || "-"}</code></DetailRow>
          ))}
        </DetailsTable>
        <Divider sx={{mt: 1}} />
      </CardContent>
      <CardActions sx={{justifyContent: "space-between", flexWrap: "wrap"}}>
        <IdentifyButton unit={unit} />
        {children}
      </CardActions>
    </Card>
)}


function formatBytes(bytes) {
  if (bytes == null) {
    return "-";
  }

  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }

  const precision = unitIndex === 0 ? 0 : 1;
  return `${value.toFixed(precision)} ${units[unitIndex]}`;
}

function systemSpaceUsedPercent(space) {
  if (!space?.total_bytes) {
    return 0;
  }

  return Math.min(100, Math.max(0, ((space.total_bytes - space.available_bytes) / space.total_bytes) * 100));
}

function hasLowAvailableSpace(space) {
  if (!space?.total_bytes) {
    return false;
  }

  return (space.available_bytes / space.total_bytes) < 0.1;
}

function SpaceProgressRow({label, space}) {
  const usedPercent = systemSpaceUsedPercent(space);
  const isLowSpace = hasLowAvailableSpace(space);

  return (
    <Box sx={{ mt: 2 }}>
      <Box sx={{ display: "flex", justifyContent: "space-between", mb: 0.75 }}>
        <Typography variant="body2" component="div">
          {label}
        </Typography>
        <Typography variant="body2" component="div" color={isLowSpace ? "error" : "text.secondary"}>
          {formatBytes(space?.total_bytes - space?.available_bytes)} of {formatBytes(space?.total_bytes)} used
        </Typography>
      </Box>
      <BorderLinearProgress variant="determinate" value={usedPercent} isLowSpace={isLowSpace} />
    </Box>
  );
}

function SystemSpaceCard({unit, isLeader}) {
  const [space, setSpace] = React.useState(null);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState(null);

  React.useEffect(() => {
    let isActive = true;

    async function fetchSystemSpace() {
      setLoading(true);
      setError(null);
      try {
        const [disk, memory] = await Promise.all([
          readUnit(unit, isLeader, "system/disk_space"),
          readUnit(unit, isLeader, "system/memory"),
        ]);

        if (isActive) {
          setSpace({disk, memory});
        }
      } catch (err) {
        console.error(err);
        if (isActive) {
          setError(`Could not load system space for ${unit}. Check the connection and reload.`);
        }
      } finally {
        if (isActive) {
          setLoading(false);
        }
      }
    }

    fetchSystemSpace();

    return () => {
      isActive = false;
    };
  }, [unit, isLeader]);

  return (
    <Card>
      <CardContent sx={{p: 2}}>
        <Typography variant="h6" component="h2">
          System space
        </Typography>

        {loading && <LoadingState label="Loading system space" />}

        {error && (
          <Alert severity="error" sx={{mt: 2}}>{error}</Alert>
        )}

        {!loading && !error && space && (
          <React.Fragment>
            <SpaceProgressRow label="Disk" space={space.disk} />
            <SpaceProgressRow label="Memory" space={space.memory} />
          </React.Fragment>
        )}
      </CardContent>
    </Card>
  );
}




function UnitJobs({unit, isLeader}) {
  const [jobs, setJobs] = React.useState(null);
  const [error, setError] = React.useState(null);
  const [restartingJob, setRestartingJob] = React.useState(null);

  React.useEffect(() => {
    let ignore = false;
    async function loadJobs() {
      try {
        const [running, web] = await Promise.all([
          readUnit(unit, isLeader, "long_running_jobs/running"),
          isLeader ? readUnit(unit, isLeader, "system/web_server/status") : null,
        ]);
        const jobsByName = new Map();
        if (isLeader) jobsByName.set("mqtt_to_db_streaming", null);
        jobsByName.set("monitor", null);
        running.forEach(job => jobsByName.set(job.job_name, job));
        const rows = Array.from(jobsByName, ([name, job]) => {
          return {name, state: job ? "ready" : "disconnected", experiment: job?.experiment};
        });
        if (web) rows.unshift({name: "web server and queue", state: web.state, web: true});
        if (!ignore) setJobs(rows);
      } catch {
        if (!ignore) setError(`Could not load jobs for ${unit}. Check the connection and reload.`);
      }
    }
    loadJobs();
    return () => { ignore = true; };
  }, [unit, isLeader]);

  async function restart(job) {
    setRestartingJob(job.name);
    setError(null);
    try {
      if (isLeader) {
        const response = job.web
          ? await fetch("/unit_api/system/web_server/restart", {method: "POST"})
          : await fetch("/unit_api/jobs/stop", {
              method: "POST",
              body: JSON.stringify({job_name: job.name}),
              headers: {"Content-Type": "application/json"},
            });
        if (!response.ok) throw new Error(response.statusText);
      } else {
        const experiment = experimentPathSegment(job.experiment || "$experiment");
        const payload = await fetchTaskResult(
          `/api/units/${unit}/jobs/stop/job_name/${encodeURIComponent(job.name)}/experiments/${experiment}`,
          {fetchOptions: {method: "POST"}},
        );
        getUnitTaskResult(payload, unit);
      }
    } catch {
      setError(`Could not restart ${job.name} on ${unit}. Check the system logs and try again.`);
    } finally {
      setRestartingJob(null);
    }
  }

  return (
    <Card>
      <CardContent>
        <Typography variant="h6" component="h2">Long-running jobs</Typography>
        {error && <Alert severity="error">{error}</Alert>}
        {!jobs && !error && <LoadingState label="Loading long-running jobs" />}
        {jobs && (
          <TableContainer>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Job name</TableCell>
                  <TableCell align="right">Status</TableCell>
                  <TableCell sx={{width: 36}} />
                </TableRow>
              </TableHead>
              <TableBody>
                {jobs.map(job => (
                  <ZebraTableRow key={job.name}>
                    <TableCell>{job.name}</TableCell>
                    <TableCell align="right"><StateTypography state={job.state}/></TableCell>
                    <TableCell align="right">
                      <RestartJobMenu jobName={job.name} onRestart={() => restart(job)} isRestarting={restartingJob === job.name} />
                    </TableCell>
                  </ZebraTableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        )}
      </CardContent>
    </Card>
  );
}

const accessoryTests = {
  test_mlx90632_is_present: "Precision temperature sensor",
  test_oled_display_is_present: "OLED display",
};

function Accessories({unit}) {
  const {client, subscribeToTopic, unsubscribeFromTopic} = useMQTT();
  const [results, setResults] = React.useState({});
  const {data: camera, error} = useCameraResource({
    url: `/api/workers/${encodeURIComponent(unit)}/camera/experiments/${experimentPathSegment("$experiment")}/status`,
  });

  React.useEffect(() => {
    if (!client) return;
    // Plugin tests can be present on a worker without appearing in the leader's job descriptor.
    const topics = Object.keys(accessoryTests).map(test => `pioreactor/${unit}/$experiment/self_test/${test}`);
    const onResult = (topic, message) => {
      const test = topic.split("/").pop();
      const value = message.toString();
      const result = value === "1" ? "Passed" : value === "0" ? "Failed" : null;
      setResults(previous => ({...previous, [test]: result}));
    };

    // A result cleared while disconnected won't be replayed by the broker.
    const resetResults = () => setResults({});
    client.on("connect", resetResults);
    subscribeToTopic(topics, onResult, "InventoryAccessories");
    return () => {
      client.off("connect", resetResults);
      unsubscribeFromTopic(topics, "InventoryAccessories");
    };
  }, [client, subscribeToTopic, unsubscribeFromTopic, unit]);

  const showCamera = !error && (camera?.mock || camera?.detection_status === "detected");
  const tested = Object.entries(accessoryTests).filter(([test]) => results[test]);
  if (!showCamera && !tested.length) return null;

  return (
    <>
      <Divider sx={{mt: 1}} />
      <Typography variant="subtitle1" component="h3" sx={{fontWeight: 500, mt: 1}}>Accessories</Typography>
      <DetailsTable>
        {showCamera && (
          <DetailRow label="Camera"><code>{camera.mock ? "Simulated" : "Detected"}</code></DetailRow>
        )}
        {tested.map(([test, name]) => (
          <DetailRow key={test} label={name}>
            <code>{results[test]}</code>
            <Typography component="span" variant="body2" color="text.secondary" sx={{ml: 1}}>
              Last self-test
            </Typography>
          </DetailRow>
        ))}
      </DetailsTable>
    </>
  );
}

function ModelAndHardwareCard({worker, versions, models, onChange}) {
  const {hash} = useLocation();
  const card = React.useRef(null);
  React.useEffect(() => {
    if (hash === "#hardware-card") card.current.scrollIntoView();
  }, [hash]);

  const serial = versions.hat_serial === "00000000-0000-0000-0000-000000000000" ? null : versions.hat_serial;
  const hardware = [
    ["HAT version", versions.hat],
    ["Firmware version", versions.firmware],
    ["HAT serial number", serial],
  ];

  return (
    <Card id="hardware-card" ref={card} sx={{scrollMarginTop: "112px"}}>
      <CardContent sx={{pb: 0}}>
        <Typography variant="h6" component="h2">Model and hardware</Typography>
        <Divider sx={{my: "5px"}} />
        {models === null && <LoadingState label="Loading models" />}
        <DetailsTable>
          {models !== null && (
            <DetailRow label="Model">
              {models.length ? (
                <WorkerModelSelect unit={worker.pioreactor_unit} model={worker} models={models} onChange={onChange} />
              ) : (
                <Alert severity="error">No models available. Check the cluster configuration and reload.</Alert>
              )}
            </DetailRow>
          )}
          {hardware.map(([label, value]) => (
            <DetailRow key={label} label={label}><code>{value || "-"}</code></DetailRow>
          ))}
        </DetailsTable>
        <Accessories unit={worker.pioreactor_unit} />
        <Divider sx={{mt: 1}} />
        <PumpInventory key={worker.pioreactor_unit} unit={worker.pioreactor_unit}/>
      </CardContent>
      <CardActions>
        <WorkerSelfTest unit={worker.pioreactor_unit} disabled={!worker.is_active} />
      </CardActions>
    </Card>
  );
}

function InventoryDetails({unit, isLeader}) {
  useDocumentTitle(`Pioreactor ~ Inventory ~ ${unit}`);
  const [worker, setWorker] = React.useState();
  const [versions, setVersions] = React.useState({});
  const models = useAvailableModels(Boolean(worker));
  const [error, setError] = React.useState(null);

  React.useEffect(() => {
    let ignore = false;
    fetch("/api/workers")
      .then(response => {
        if (!response.ok) throw new Error(response.statusText);
        return response.json();
      })
      .then(workers => {
        if (ignore) return;
        const match = workers.find(item => item.pioreactor_unit === unit);
        setWorker(match ?? null);
        if (!match && !isLeader) setError("Could not find this Pioreactor. Check the inventory and try again.");
      })
      .catch(() => {
        if (!ignore) setError("Could not load inventory. Check the connection and reload.");
      });
    return () => { ignore = true; };
  }, [unit, isLeader]);

  return (
    <>
      <PageHeader
        navigation={(
          <Button component={Link} to="/inventory">
            <ArrowBackIcon fontSize="small" sx={textIcon} /> Back to inventory
          </Button>
        )}
      />
      <Typography
        variant="h5"
        component="h1"
        sx={{
          display: "flex",
          alignItems: "center",
          fontWeight: "bold",
          mb: 2,
          overflowWrap: "anywhere",
          "& .MuiBadge-root": {display: {md: "inline-flex"}},
        }}
      >
        <PioreactorIconWithModel
          badgeContent={modelBadgeContent(worker, models)}
          color={worker && !worker.is_active ? inactiveGrey : "inherit"}
        />
        <span>{unit}{isLeader && " (leader)"}</span>
      </Typography>
      {!isLeader && worker === undefined && !error && <LoadingState label="Loading inventory" />}
      {error && <Alert severity="error">{error}</Alert>}
      {(isLeader || worker) && (
        <Grid container spacing={2} sx={{alignItems: "flex-start"}}>
          <Grid container spacing={2} size={{lg: 5, xs: 12}}>
            <Grid size={12}>
              <UnitCard unit={unit} isLeader={isLeader} versions={versions} setVersions={setVersions}>
                <ManageUnitMenu
                  unit={unit}
                  isActive={worker?.is_active}
                  onStatusChange={is_active => setWorker(current => ({...current, is_active}))}
                />
              </UnitCard>
            </Grid>
            <Grid size={12}><SystemSpaceCard unit={unit} isLeader={isLeader}/></Grid>
            <Grid size={12}><UnitJobs unit={unit} isLeader={isLeader}/></Grid>
            <Grid size={12}><UsbDriveCard unit={isLeader ? undefined : unit}/></Grid>
          </Grid>
          <Grid container spacing={2} size={{lg: 7, xs: 12}}>
            {worker && (
              <Grid size={12}>
                <ModelAndHardwareCard
                  worker={worker}
                  versions={versions}
                  models={models}
                  onChange={({model_name, model_version}) => setWorker(current => ({...current, model_name, model_version}))}
                />
              </Grid>
            )}
            <Grid size={12}><DirectoryNavigatorCard unit={unit} isLeader={isLeader}/></Grid>
            <Grid size={12}><LogTableByUnit experiment="$experiment" unit={unit} level="debug"/></Grid>
          </Grid>
        </Grid>
      )}
    </>
  );
}

export default function InventoryUnit({config}) {
  const {pioreactorUnit} = useParams();
  const {search, hash} = useLocation();
  const leader = config?.["cluster.topology"]?.leader_hostname;
  if (config === null) return <LoadingState label="Loading configuration" />;
  if (!leader) return <Alert severity="error">Could not identify the leader. Check the cluster configuration and reload.</Alert>;
  if (!pioreactorUnit) {
    return <Navigate replace to={{pathname: inventoryPath(leader), search, hash}} />;
  }
  return <InventoryDetails key={pioreactorUnit} unit={pioreactorUnit} isLeader={pioreactorUnit === leader} />;
}
