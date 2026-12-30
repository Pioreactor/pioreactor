import useDocumentTitle from "./hooks/useDocumentTitle";
import useRunningActivities from "./hooks/useRunningActivities";
import PageHeader from "./components/PageHeader";
import { uiColors } from "./theme/colors";
import React, {useState, useEffect, useCallback} from "react";
import Dialog from '@mui/material/Dialog';
import DialogTitle from '@mui/material/DialogTitle';
import DialogContent from '@mui/material/DialogContent';
import Grid from '@mui/material/Grid';
import Card from '@mui/material/Card';
import CardActions from '@mui/material/CardActions';
import CardContent from '@mui/material/CardContent';
import MenuItem from '@mui/material/MenuItem';
import ListSubheader from '@mui/material/ListSubheader';
import Select from '@mui/material/Select';
import InputLabel from '@mui/material/InputLabel';
import Chip from '@mui/material/Chip';
import Typography from '@mui/material/Typography';
import { useMQTT } from './providers/MQTTContext';
import ManageInventoryMenu from './components/ManageInventoryMenu';
import Box from '@mui/material/Box';
import FormControlLabel from '@mui/material/FormControlLabel';
import FormControl from '@mui/material/FormControl';
import Button from '@mui/material/Button';
import Switch from '@mui/material/Switch';
import AddIcon from '@mui/icons-material/Add';
import ErrorOutlineOutlinedIcon from '@mui/icons-material/ErrorOutlineOutlined';
import FlareIcon from '@mui/icons-material/Flare';
import TextField from '@mui/material/TextField';
import Tooltip from '@mui/material/Tooltip';
import CheckIcon from '@mui/icons-material/Check';
import Divider from '@mui/material/Divider';
import RemoveCircleOutlineRoundedIcon from '@mui/icons-material/RemoveCircleOutlineRounded';
import CircularProgress from '@mui/material/CircularProgress';
import Backdrop from '@mui/material/Backdrop';
import { useConfirm } from 'material-ui-confirm';
import { useNavigate, Link } from 'react-router';
import UnderlineSpan from "./components/UnderlineSpan";
import PioreactorIcon from "./components/PioreactorIcon";
import PioreactorIconWithModel from "./components/PioreactorIconWithModel";
import { getConfig } from "./utils/config";
import { byUnit, compareNatural, sortNatural } from "./utils/naturalSort";
import { disconnectedGrey, lostRed, inactiveGrey, readyGreen } from "./utils/color";
import PlayCircleOutlinedIcon from '@mui/icons-material/PlayCircleOutlined';
import Snackbar from './components/Snackbar';
import Menu from "@mui/material/Menu";
import ListItemText from "@mui/material/ListItemText";
import ArrowDropDownIcon from '@mui/icons-material/ArrowDropDown';
import Alert from '@mui/material/Alert';
import RefreshIcon from '@mui/icons-material/Refresh';
import SelfTestDialog from "./components/SelfTestDialog";
import { checkTaskCallback, fetchTaskResult, getUnitTaskResult } from "./utils/tasks";
import { experimentPathSegment } from "./utils/url";
import { getJobDescriptor } from "./utils/jobs";



import { useExperiment } from './providers/ExperimentContext';
import DialogCloseButton from "./components/DialogCloseButton";
import { textIcon } from "./theme";

function useSelfTestJobDefinition() {
  const [definition, setDefinition] = useState(null);

  useEffect(() => {
    let isActive = true;
    getJobDescriptor("self_test")
      .then((job) => {
        if (!isActive) {
          return;
        }
        setDefinition(job);
      })
      .catch(() => {});

    return () => {
      isActive = false;
    };
  }, []);

  return definition;
}

function parsePayloadToType(payloadString, typeOfSetting) {
  if (typeOfSetting === "numeric") {
    return [null, ""].includes(payloadString) ? payloadString : parseFloat(payloadString);
  }
  if (typeOfSetting === "boolean") {
    if ([null, ""].includes(payloadString)) {
      return null;
    }
    return (["1", "true", "True", 1].includes(payloadString));
  }
  return payloadString;
}


function Header(props) {
  const leaderHostname = props.config?.["cluster.topology"]?.leader_hostname ?? null;

  return (
    <PageHeader
      title="Inventory"
      actions={(
        <>
          <AddNewPioreactor setWorkers={props.setWorkers} availableModels={props.availableModels}/>
          <Divider orientation="vertical" flexItem variant="middle"/>
          <ManageInventoryMenu showSyncClocks leaderHostname={leaderHostname}/>
        </>
      )}
    />
  )
}






function ipv4AddressIsValid(value) {
  const parts = value.split(".");
  return parts.length === 4 && parts.every((part) => {
    if (!/^\d+$/.test(part)) {
      return false;
    }
    const octet = Number(part);
    return octet >= 0 && octet <= 255 && String(octet) === part;
  });
}

function formatWorkerSetupErrorMessage({error, cause, remediation}) {
  return [
    "Unable to complete connection.",
    error,
    cause ? `Cause: ${cause}` : null,
    remediation ? `Remediation: ${remediation}` : null,
  ].filter(Boolean).join(" ");
}

function AddNewPioreactor({setWorkers, availableModels = []}){
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [ipv4Address, setIpv4Address] = useState("");
  const [model, setModel] = React.useState(["pioreactor_40ml", "1.5"])

  const [isError, setIsError] = useState(false)
  const [errorMsg, setErrorMsg] = useState("")

  const [isSuccess, setIsSuccess] = useState(false)
  const [successMsg, setSuccessMsg] = useState("")

  const [isRunning, setIsRunning] = useState(false)
  const [expectedPathMsg, setExpectedPathMsg] = useState("")

  // Discovery state for auto-detected workers
  const [discoveredWorkers, setDiscoveredWorkers] = useState([]);
  const [isDiscovering, setIsDiscovering] = useState(false);
  const loadDiscoveredWorkers = useCallback(() => {
    setIsDiscovering(true);
    fetch('/api/workers/discover')
      .then((res) => res.json())
      .then((data) => setDiscoveredWorkers(data))
      .catch(() => setDiscoveredWorkers([]))
      .finally(() => setIsDiscovering(false));
  }, []);

  useEffect(() => {
    if (open) {
      loadDiscoveredWorkers();
    }
  }, [open, loadDiscoveredWorkers]);

  const handleClickOpen = () => {
    setOpen(true);
  };

  const handleClose = () => {
    setOpen(false);
  };

  const handleNameChange = evt => {
    setName(evt.target.value)
  }

  const onSubmit = (event) =>{
    event.preventDefault()
    const trimmedIpv4Address = ipv4Address.trim();
    if (!name) {
      setIsError(true)
      setErrorMsg("Provide the hostname for the new Pioreactor worker")
      return
    }
    else if (!model) {
      setIsError(true)
      setErrorMsg("Provide the model for the new Pioreactor worker. You can change the model later, too.")
      return
    }
    else if (trimmedIpv4Address && !ipv4AddressIsValid(trimmedIpv4Address)) {
      setIsError(true)
      setErrorMsg("Provide a valid IPv4 address, or leave the IPv4 field blank.")
      return
    }
    setIsError(false)
    setIsSuccess(false)
    setIsRunning(true)
    setExpectedPathMsg("Setting up your new Pioreactor...")
    const requestBody = {name: name, model: model[0], version: model[1]};
    if (trimmedIpv4Address) {
      requestBody.ipv4_address = trimmedIpv4Address;
    }
    fetch('/api/workers/setup', {
        method: "POST",
        body: JSON.stringify(requestBody),
        headers: {
          'Accept': 'application/json',
          'Content-Type': 'application/json'
        },
    })
    .then(async (response) => {
        const data = await response.json()
        if (!response.ok) {
          throw new Error(formatWorkerSetupErrorMessage(data))
        }
        // Setup can take a few minutes: finding the worker, SSH, then the worker configures itself.
        await checkTaskCallback(data.result_url_path, {maxRetries: 600, delayMs: 1000})
    })
    .then(() => {
        setIsSuccess(true)
        setName("")
        setIpv4Address("")
        setWorkers((prevWorkers) => [
          ...prevWorkers,
          {
            pioreactor_unit: name,
            is_active: true,
            model_name: model[0],
            model_version: model[1],
            ipv4_address: requestBody.ipv4_address || null,
          },
        ].sort((a, b) => compareNatural(a.pioreactor_unit, b.pioreactor_unit)))
        setSuccessMsg(`Success! Rebooting ${name} now. Add another?`)
    })
    .catch((err) => {
        setIsError(true)
        setErrorMsg(err.message)
    })
    .finally(() => {
        setIsRunning(false)
        setExpectedPathMsg("")
    })
  }

  const standard = availableModels.filter(m => !(m.is_contrib) && !(m.is_legacy));
  const contrib = availableModels.filter(m => (m.is_contrib));
  const legacy = availableModels.filter(m => (m.is_legacy));
  const modelValue = `${model[0]}::${model[1]}`;
  const selectValue = availableModels.some(
    ({model_name, model_version}) => model_name === model[0] && String(model_version) === String(model[1])
  ) ? modelValue : "";
  return (
    <React.Fragment>
    <Button
      id="add-new-pioreactor-button"
      onClick={handleClickOpen}
      sx={{   mr: 0 }}
      color="primary"
    >
      <AddIcon fontSize="small" sx={textIcon}/> Add new Pioreactor
    </Button>
    <Dialog open={open} onClose={handleClose} aria-labelledby="form-dialog-title">
      <DialogTitle>
        Add a new Pioreactor to your cluster
        <DialogCloseButton onClick={handleClose} />
      </DialogTitle>
      <DialogContent>
        <p>First, follow the <a rel="noopener noreferrer" target="_blank" href="https://docs.pioreactor.com/user-guide/software-set-up#adding-additional-workers-to-your-cluster">worker setup instructions</a> to install the Pioreactor image on your new Pioreactor.</p>

        <Typography component="p">Before continuing, confirm that:</Typography>
        <ol>
          <li>The image installation is complete.</li>
          <li>The new Pioreactor is powered on, and its blue LED has blinked.</li>
        </ol>
        <Typography component="p">
          Provide the hostname used when installing the Pioreactor image and select the Pioreactor model. You can change the model later.
        </Typography>
        <Box sx={{ mt: 2, mb: 2 }}>
          <Box sx={{ display: "flex", alignItems: "center", mb: 0 }}>
            <Typography variant="subtitle1" sx={{ mr: 1 }}>Discovered available workers:</Typography>
            <Button size="small" onClick={loadDiscoveredWorkers} loading={isDiscovering}>
              <RefreshIcon fontSize="small" sx={textIcon} /> Refresh
            </Button>
          </Box>
          {isDiscovering ? (
            <CircularProgress size={20} sx={{ mt: 1 }} />
          ) : discoveredWorkers.length === 0 ? (
            <Typography variant="body2" component="p" color="textSecondary">No workers found. Discovery may not find every available Pioreactor.</Typography>
          ) : <>
              <Typography variant="body2" component="p" color="textSecondary" gutterBottom>Discovery may not find every available Pioreactor.</Typography>
              {discoveredWorkers.map((w) => (
                <Chip
                  icon={<PioreactorIcon/>}
                  key={w.pioreactor_unit}
                  label={w.pioreactor_unit}
                  onClick={() => setName(w.pioreactor_unit)}
                  sx={{ mr: 1, mb: 1 }}
                />
              ))}

            </>
        }
        </Box>
        <div>
          <TextField
            required
            size="small"
            id="new-pioreactor-name"
            label="Hostname"
            variant="outlined"
            sx={{mt: "15px", maxWidth: "195px"}}
            onChange={handleNameChange}
            value={name}
          />
          <FormControl required sx={{mt: "15px", ml: "10px", minWidth: "195px"}} variant="outlined" size="small">
            <InputLabel id="add-model-label">Pioreactor model</InputLabel>
            <Select
              labelId="add-model-label"
              value={selectValue}
              onChange={(evt) => {
                const [modelName, modelVersion] = String(evt.target.value).split('::');
                setModel([modelName, modelVersion]);
              }}
              label="Pioreactor model"
              MenuProps={{ disablePortal: true }}
              renderValue={(val) => {
                const [mn, mv] = String(val).split('::');
                const m = availableModels.find(x => x.model_name === mn && String(x.model_version) === String(mv));
                return m ? m.display_name : `${mn}, v${mv}`;
              }}
            >
              {standard.length > 0 && <ListSubheader disableSticky>Latest</ListSubheader>}
              {standard.map(({ model_name, model_version, display_name }) => (
                <MenuItem key={`${model_name}-${model_version}`} value={`${model_name}::${model_version}`}>
                  {display_name}
                </MenuItem>
              ))}
              {contrib.length > 0 && <ListSubheader disableSticky>Custom</ListSubheader>}
              {contrib.map(({ model_name, model_version, display_name }) => (
                <MenuItem key={`${model_name}-${model_version}`} value={`${model_name}::${model_version}`}>
                  {display_name}
                </MenuItem>
              ))}
              {legacy.length > 0 && <ListSubheader disableSticky>Legacy</ListSubheader>}
              {legacy.map(({ model_name, model_version, display_name }) => (
                <MenuItem key={`${model_name}-${model_version}`} value={`${model_name}::${model_version}`}>
                  {display_name}
                </MenuItem>
              ))}

            </Select>
          </FormControl>
          <TextField
            size="small"
            id="new-pioreactor-ipv4"
            label="IPv4 address (optional)"
            variant="outlined"
            sx={{mt: "15px", maxWidth: "215px"}}
            onChange={(evt) => setIpv4Address(evt.target.value)}
            value={ipv4Address}
          />

        </div>

        <Box sx={{minHeight: "60px", alignItems: "center", display: "flex"}}>
          {isError   ? <Alert severity="error">{errorMsg}</Alert> : <React.Fragment/>}
          {isRunning ? <p>{expectedPathMsg}</p> : <React.Fragment/>}
          {isSuccess ? <p><CheckIcon sx={{verticalAlign: "middle", m: "0px 3px", color: readyGreen}}/>{successMsg}</p>      : <React.Fragment/>}
        </Box>

        <Box sx={{display: "flex", justifyContent: "flex-end"}}>
          <Button
            variant="contained"
            color="primary"
            sx={{mt: "10px"}}
            onClick={onSubmit}
            type="submit"
            loading={isRunning}
            disabled={!name || !model}
          >
            <PioreactorIcon fontSize="small" sx={textIcon} /> Add new Pioreactor
          </Button>
        </Box>

      </DialogContent>
    </Dialog>
    </React.Fragment>
  );}


function WorkerCard({
  worker,
  config,
  leaderVersion,
  availableModels = [],
  experimentAssigned = null,
  onExperimentAssignmentChange = () => {},
}) {
  const unit = worker.pioreactor_unit
  const isLeader = (config['cluster.topology']?.leader_hostname === unit)
  const [activeStatus, setActiveStatus] = React.useState(worker.is_active ? "active" : "inactive")
  const [model, setModel] = React.useState([worker.model_name, worker.model_version])

  const currentModelDetails =
    availableModels.find(
      ({model_name, model_version}) => model_name === model[0] && model_version === model[1]
    );
  const currentModelCapacity = currentModelDetails ? currentModelDetails.reactor_capacity_ml : "";
  const modelBadgeContent = model[0]?.endsWith("XR") ? "XR" : currentModelCapacity;


  const {client, subscribeToTopic, unsubscribeFromTopic} = useMQTT();
  const selfTestDefinition = useSelfTestJobDefinition();
  const { activities: runningActivities, refresh: refreshRunningActivities } = useRunningActivities(unit);
  const isModelLocked = runningActivities.length > 0;
  const [state, setState] = React.useState(null)
  const [versions, setVersions] = React.useState({})
  const [ipv4, setIpv4] = React.useState(worker.ipv4_address || null)
  const [WLANaddress, setWLANaddress] = React.useState(null)
  const [ETHAddress, setETHAddress] = React.useState(null)
  const [selfTestJob, setSelfTestJob] = React.useState(null)
  const { selectExperiment } = useExperiment();
  const navigate = useNavigate()
  const [snackbarOpen, setSnackbarOpen] = useState(false);
  const [snackbarMessage, setSnackbarMessage] = useState('');
  const selfTestExperiment = "$experiment";


  const isActive = () => {
    return activeStatus === "active"
  }

  const handleSnackbarClose = (e, reason) => {
    if (reason === 'clickaway') {
      return;
    }
    setSnackbarOpen(false)
  }
  const showSnackbar = (message) => {
    setSnackbarMessage(message);
    setSnackbarOpen(true);
  };

  const selfTestSettingTypes = React.useMemo(() => {
    if (!selfTestDefinition) {
      return {};
    }
    return selfTestDefinition.published_settings.reduce((acc, field) => {
      acc[field.key] = field.type;
      return acc;
    }, {});
  }, [selfTestDefinition]);

  React.useEffect(() => {
    if (!selfTestDefinition) {
      return;
    }
    const publishedSettings = {};
    for (const field of selfTestDefinition.published_settings) {
      publishedSettings[field.key] = {
        value: field.default || null,
        type: field.type,
      };
    }
    setSelfTestJob({ state: null, publishedSettings });
  }, [selfTestDefinition]);

  const onSelfTestData = React.useCallback((topic, message, _packet) => {
    if (!message || !topic) return;

    const [job, setting] = topic.toString().split('/').slice(-2);
    if (job !== "self_test") {
      return;
    }
    if (setting === "$state") {
      setSelfTestJob((prev) => (prev ? { ...prev, state: message.toString() } : prev));
      return;
    }
    const payload = parsePayloadToType(message.toString(), selfTestSettingTypes[setting]);
    setSelfTestJob((prev) => {
      if (!prev) {
        return prev;
      }
      const previousSetting = prev.publishedSettings[setting] || { type: selfTestSettingTypes[setting] };
      return {
        ...prev,
        publishedSettings: {
          ...prev.publishedSettings,
          [setting]: {
            ...previousSetting,
            value: payload,
          },
        },
      };
    });
  }, [selfTestSettingTypes]);

  const onMonitorData = (topic, message, _packet) => {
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

  const getIndicatorDotColor = (state) => {
    if (state === "disconnected") {
      return disconnectedGrey
    }
    else if (state === "lost"){
      return lostRed
    }
    else if (state === null){
      return uiColors.noData
    }
    else {
      return uiColors.online
    }
  }

  const getInicatorLabel = (state, isActive) => {
    if ((state === "disconnected") && isActive) {
      return "Offline"
    }
    else if ((state === "disconnected") && !isActive){
      return "Inactive, change status in Inventory"
    }
    else if (state === "lost"){
      return "Lost, something went wrong. Try manually power-cycling the unit."
    }
    else if (state === null){
      return "Waiting for information..."
    }
    else {
      return "Online"
    }
  }

  const handleModelChange = async (event) => {
    const [modelName, modelVersion] = event.target.value.split(',');
    const selectedModel = availableModels.find(
      ({model_name, model_version}) => model_name === modelName && String(model_version) === String(modelVersion)
    );
    const displayName = selectedModel ? selectedModel.display_name : `${modelName}, v${modelVersion}`;
    try {
      const response = await fetch(`/api/workers/${unit}/model`, {
        method: "PUT",
        body: JSON.stringify({model_name: modelName, model_version: modelVersion}),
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

      setModel([modelName, modelVersion]);
      showSnackbar(`Updated ${unit} to ${displayName}`);
    } catch (error) {
      // An activity may have started since the last check.
      refreshRunningActivities();
      showSnackbar(`Failed to update ${unit}: ${error.message}`);
    }
  }

  const indicatorDotColor = getIndicatorDotColor(state)
  const indicatorDotShadow = 2
  const indicatorLabel = getInicatorLabel(state, isActive())


  React.useEffect(() => {
    if (!unit || !client) {
      return undefined;
    }
    const topic = `pioreactor/${unit}/$experiment/monitor/+`;
    subscribeToTopic(topic, onMonitorData, "WorkerCard");

    return () => {
      unsubscribeFromTopic(topic, "WorkerCard");
    };
  }, [unit, client, subscribeToTopic, unsubscribeFromTopic]);

  React.useEffect(() => {
    if (!client || !selfTestDefinition) {
      return undefined;
    }
    const baseTopic = `pioreactor/${unit}/${selfTestExperiment}/self_test`;
    const topics = [
      `${baseTopic}/$state`,
      ...selfTestDefinition.published_settings.map((setting) => `${baseTopic}/${setting.key}`),
    ];
    subscribeToTopic(topics, onSelfTestData, "WorkerCard-self-test");
    return () => {
      unsubscribeFromTopic(topics, "WorkerCard-self-test");
    };
  }, [client, onSelfTestData, selfTestDefinition, subscribeToTopic, unsubscribeFromTopic, unit]);

  const handleStatusChange = async (event) => {
    const newStatus = event.target.checked ? "active" : "inactive";

    try {
      const response = await fetch(`/api/workers/${unit}/is_active`, {
        method: "PUT",
        body: JSON.stringify({is_active: Number(event.target.checked) }),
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

      setActiveStatus(newStatus);
      showSnackbar(`Set ${unit} to ${newStatus}.`);
    } catch (error) {
      showSnackbar(`Failed to update ${unit}: ${error.message}`);
    }
  };

  const onExperimentClick = () => {
    selectExperiment(experimentAssigned)
    navigate("/overview")
  }


  const softwareVersion = () => {
    const { app: workerVersion } = versions;

    if (!workerVersion) return "-";

    if (leaderVersion && workerVersion !== leaderVersion) {
      return (
        <UnderlineSpan title={`Not aligned with leader's version, ${leaderVersion}`}>
          {workerVersion} <ErrorOutlineOutlinedIcon fontSize="small" sx={{ verticalAlign: "middle", ml: "-5px", mb: "3px", color: lostRed }} />
        </UnderlineSpan>
      );
    }

    return workerVersion;
  };

  const standard = availableModels.filter(m => !(m.is_contrib) && !(m.is_legacy));
  const contrib = availableModels.filter(m => (m.is_contrib));
  const legacy = availableModels.filter(m => (m.is_legacy));
  const modelValue = `${model[0]},${model[1]}`;
  const hasSelectedModel = Boolean(model[0] && model[1]);
  const hasAvailableModel = availableModels.some(
    ({model_name, model_version}) => model_name === model[0] && String(model_version) === String(model[1])
  );
  const selectValue = hasAvailableModel ? modelValue : "";
  const showModelError = !hasSelectedModel || (availableModels.length > 0 && !hasAvailableModel);
  const selectedModelDisplayName = availableModels.find(
    ({model_name, model_version}) => `${model_name},${model_version}` === selectValue
  )?.display_name;
  return (
    <>
    <Card sx={{ minWidth: 275 }}>
      <CardContent>

        <Box sx={{display: "flex", justifyContent: "space-between"}}>

          <Box sx={{display: "flex", justifyContent: "left"}}>
            <PioreactorIconWithModel badgeContent={modelBadgeContent} color={isActive() ? "inherit" : inactiveGrey} />
            <Typography sx={{
                fontSize: 20,
                color: uiColors.text,
                fontWeight: 500,
                ...(isActive() ? {} : { color: inactiveGrey }),
              }}
              gutterBottom>

              {unit}

            </Typography>
            <Tooltip title={indicatorLabel} placement="right">
              <div>
                <div className="indicator-dot" style={{boxShadow: `0 0 ${indicatorDotShadow}px ${indicatorDotColor}, inset 0 0 12px  ${indicatorDotColor}`}}/>
              </div>
            </Tooltip>
          </Box>

          <div>
          <FormControl component="fieldset">
            <FormControlLabel
              checked={isActive()}
              control={<Switch color="primary" onChange={handleStatusChange}  size="small" />}
              label={activeStatus ==="active" ? "Active" : "Inactive"}
              labelPlacement="start"
            />
          </FormControl>
          </div>


        </Box>

        <Box sx={{display: "flex", justifyContent: "left", ml: .5}}>
          {experimentAssigned ? (
            <>
            <Typography variant="subtitle2" sx={{color: isActive() ? "inherit" : inactiveGrey}}> Assigned to <Chip icon=<PlayCircleOutlinedIcon/> disabled={!isActive()} size="small" label={experimentAssigned} component={Link} clickable onClick={onExperimentClick} data-experiment-name={experimentAssigned} /> </Typography>
            </>)
          : <Typography variant="subtitle2" sx={{color: isActive() ? "inherit" : inactiveGrey}}> Unassigned </Typography>
        }
        </Box>

        <Divider sx={{m: "5px 0px"}}/>

        <Box component="table" sx={{borderCollapse: "separate", borderSpacing: "5px", fontSize: "0.90rem"}}>
          <Box component="tbody" sx={{color: isActive() ? "inherit" : inactiveGrey}}>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                Model
            </Box>
            <td >
              <FormControl variant="standard" error={showModelError} disabled={isModelLocked}>
                <Select
                  inputProps={{
                    "aria-label": "Model",
                    "aria-describedby": isModelLocked ? `${unit}-model-locked` : undefined,
                  }}
                  variant="standard"
                  value={selectValue}
                  onChange={handleModelChange}
                  label="Model"
                  displayEmpty
                  renderValue={() => selectedModelDisplayName || (
                    <Box component="span" sx={{ display: "inline-flex", alignItems: "center", gap: 0.5, color: lostRed }}>
                      <ErrorOutlineOutlinedIcon fontSize="small" />
                      No model selected
                    </Box>
                  )}
                  disableUnderline={true}
                  sx={{
                    "& .MuiSelect-standard": {
                      color: isActive() ? "inherit" : inactiveGrey
                    }
                  }}
                >

                  {standard.length > 0 && <ListSubheader disableSticky>Latest</ListSubheader>}
                  {standard.map(({ model_name, model_version, display_name }) => (
                    <MenuItem key={`${model_name}-${model_version}`} value={`${model_name},${model_version}`}>
                      {display_name}
                    </MenuItem>
                  ))}
                  {contrib.length > 0 && <ListSubheader disableSticky>Custom</ListSubheader>}
                  {contrib.map(({ model_name, model_version, display_name }) => (
                    <MenuItem key={`${model_name}-${model_version}`} value={`${model_name},${model_version}`}>
                      {display_name}
                    </MenuItem>
                  ))}
                  {legacy.length > 0 && <ListSubheader disableSticky>Legacy</ListSubheader>}
                  {legacy.map(({ model_name, model_version, display_name }) => (
                    <MenuItem key={`${model_name}-${model_version}`} value={`${model_name},${model_version}`}>
                      {display_name}
                    </MenuItem>
                  ))}

                </Select>
              </FormControl>
            </td>
          </tr>
          {isModelLocked && (
            <tr>
              <td colSpan={2}>
                <Alert severity="warning" id={`${unit}-model-locked`}>
                  The model can&apos;t be changed while activities are running
                  ({runningActivities.map((name) => name.replaceAll("_", " ")).join(", ")}).
                  Stop them first, then change the model.
                </Alert>
              </td>
            </tr>
          )}
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                Software version
            </Box>
            <td >
              <Box component="code" sx={{backgroundColor: uiColors.codeBackground, padding: "1px 4px"}}>{softwareVersion()}</Box>
            </td>
          </tr>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                IPv4
            </Box>
            <td>
              <Box component="code" sx={{backgroundColor: uiColors.codeBackground, padding: "1px 4px"}}>{ipv4 || "-"}</Box>
            </td>
          </tr>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                Raspberry Pi
            </Box>
            <td >
              <Box component="code" sx={{backgroundColor: uiColors.codeBackground, padding: "1px 4px"}}>{versions.rpi_machine || "-"}</Box>
            </td>
          </tr>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                WLAN MAC
            </Box>
            <td>
              <Box component="code" sx={{backgroundColor: uiColors.codeBackground, padding: "1px 4px"}}>{WLANaddress || "-"}</Box>
            </td>
          </tr>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                Ethernet MAC
            </Box>
            <td>
              <Box component="code" sx={{backgroundColor: uiColors.codeBackground, padding: "1px 4px"}}>{ETHAddress || "-"}</Box>
            </td>
          </tr>
          </Box>
        </Box>
        <Divider sx={{m: "5px 0px"}}/>
      </CardContent>
      <CardActions sx={{display: "flex", justifyContent: "space-between"}}>
        <Box>
          <Blink unit={unit}/>
          <SelfTestDialog
            client={client}
            disabled={!isActive()}
            experiment={selfTestExperiment}
            unit={unit}
            label={null}
            selfTestState={selfTestJob ? selfTestJob.state : null}
            selfTestTests={selfTestJob}
          />
          <Unassign
            unit={unit}
            experimentAssigned={experimentAssigned}
            onAssignmentChange={(experiment) => onExperimentAssignmentChange(unit, experiment)}
          />
        </Box>
        <Box>
          <ManagePioreactorMenu unit={unit} isLeader={isLeader} showSnackbar={showSnackbar} />
        </Box>
      </CardActions>
    </Card>
    <Snackbar
      open={snackbarOpen}
      onClose={handleSnackbarClose}
      message={snackbarMessage}
      autoHideDuration={2500}
      key={"snackbar" + unit + "model"}
    />
    </>
)}


function Blink({unit}){

  const [flashing, setFlashing] = useState(false)


  const onClick = () => {
    setFlashing(false)
    requestAnimationFrame(() => setFlashing(true))
    fetch(`/api/workers/${unit}/blink`, {method: "POST"})
  }

  return (
    <Button className={flashing ? 'blinkled' : ''} onClick={onClick} onAnimationEnd={() => setFlashing(false)} color="primary">
      <FlareIcon color="primary" fontSize="small" sx={textIcon}/> Identify
    </Button>
)}


function Unassign({unit, experimentAssigned, onAssignmentChange}) {

  const unassignWorker = () => {
    fetch(`/api/experiments/${experimentPathSegment(experimentAssigned)}/workers/${unit}`, {method: "DELETE"})
    .then((res) => {
      if (res.ok){
        onAssignmentChange(null)
      }
    })
  };

  return (
      <Button disabled={!experimentAssigned} size="small" onClick={unassignWorker}>
        <RemoveCircleOutlineRoundedIcon fontSize="small" sx={textIcon} />Unassign
      </Button>
)}



function InventoryDisplay({
  isLoading,
  workers,
  config,
  availableModels,
  assignmentsByWorker,
  onExperimentAssignmentChange,
}){
  const [leaderVersion, setLeaderVersion] = React.useState(null)
  const {client, subscribeToTopic, unsubscribeFromTopic} = useMQTT();
  const leaderHostname = config['cluster.topology']?.leader_hostname;

  const onLeaderMonitorData = React.useCallback((topic, message, _packet) => {
    if (!message || !topic) return;

    try {
      const payload = JSON.parse(message.toString());
      setLeaderVersion(payload?.app || null);
    } catch (_error) {
      setLeaderVersion(null);
    }
  }, []);

  React.useEffect(() => {
    if (!client || !leaderHostname) {
      setLeaderVersion(null);
      return undefined;
    }

    const topic = `pioreactor/${leaderHostname}/$experiment/monitor/versions`;
    subscribeToTopic(topic, onLeaderMonitorData, "InventoryDisplay-leader-version");

    return () => {
      unsubscribeFromTopic(topic, "InventoryDisplay-leader-version");
    };
  }, [client, leaderHostname, onLeaderMonitorData, subscribeToTopic, unsubscribeFromTopic])

  return (
    <Grid container spacing={2}>
      {isLoading
        ? <Box sx={{textAlign: "center", m: 'auto', mt: "50px"}}><CircularProgress /> </Box>
        : (
          <>
            {workers.map(worker =>
              <Grid
                key={worker.pioreactor_unit}
                size={{ md: 6, xs: 12, sm: 12 }}>
                <WorkerCard
                  worker={worker}
                  config={config}
                  leaderVersion={leaderVersion}
                  availableModels={availableModels}
                  experimentAssigned={assignmentsByWorker[worker.pioreactor_unit] ?? null}
                  onExperimentAssignmentChange={onExperimentAssignmentChange}
                />
              </Grid>
            )}
            {workers.length < 4 && (
              <Grid key="add-new" size={{ md: 6, xs: 12, sm: 12 }}>
                <Card
                  variant="outlined"
                  onClick={() => document.getElementById('add-new-pioreactor-button')?.click()}
                  sx={{
                    minWidth: 275,
                    minHeight: 360,
                    border: `2px dashed ${uiColors.border}`,
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    cursor: 'pointer',
                  }}>
                  <CardContent sx={{ display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                    <PioreactorIconWithModel badgeContent={"＋"} fontSize="small" sx={textIcon} color={uiColors.textSecondary}/>
                    <Typography color="text.secondary" align="center">
                      Add new Pioreactor
                    </Typography>
                  </CardContent>
                </Card>
              </Grid>
            )}
          </>
        )}
    </Grid>
  );}



function Inventory({title}) {
  const [workers, setWorkers] = useState([]);
  const [availableModels, setAvailableModels] = useState([]);
  const [assignmentsByWorker, setAssignmentsByWorker] = useState({});
  const [config, setConfig] = useState({})
  const [isLoading, setIsLoading] = useState(true);
  const locallyChangedAssignments = React.useRef(new Set());

  useDocumentTitle(title);

  useEffect(() => {
    let isActive = true;

    getConfig((loadedConfig) => {
      if (isActive) {
        setConfig(loadedConfig);
      }
    });

    const fetchWorkers = async () => {
      try {
        const response = await fetch(`/api/workers`);
        if (!response.ok) {
          throw new Error(response.statusText);
        }
        const data = await response.json();
        if (isActive) {
          setWorkers(sortNatural(data, byUnit));
        }
      } catch (error) {
        console.error('Error fetching workers:', error);
      } finally {
        if (isActive) {
          setIsLoading(false);
        }
      }
    };

    const fetchAvailableModels = async () => {
      try {
        const response = await fetch('/api/models');
        if (!response.ok) {
          throw new Error(response.statusText);
        }
        const data = await response.json();
        if (isActive) {
          setAvailableModels(data.models || []);
        }
      } catch (error) {
        console.error('Error fetching models:', error);
      }
    };

    const fetchAssignments = async () => {
      try {
        const response = await fetch('/api/workers/assignments');
        if (!response.ok) {
          throw new Error(response.statusText);
        }
        const data = await response.json();
        if (isActive) {
          setAssignmentsByWorker((currentAssignments) => {
            const nextAssignments = {...currentAssignments};
            for (const {pioreactor_unit: unit, experiment} of data) {
              if (!locallyChangedAssignments.current.has(unit)) {
                nextAssignments[unit] = experiment;
              }
            }
            return nextAssignments;
          });
        }
      } catch (error) {
        console.error('Error fetching worker assignments:', error);
      }
    };

    fetchWorkers();
    fetchAvailableModels();
    fetchAssignments();

    return () => {
      isActive = false;
    };
  }, []);

  const handleExperimentAssignmentChange = useCallback((unit, experiment) => {
    locallyChangedAssignments.current.add(unit);
    setAssignmentsByWorker((currentAssignments) => ({
      ...currentAssignments,
      [unit]: experiment,
    }));
  }, []);

  return (
    <>
      <Grid container spacing={2} >
        <Grid
          size={{
            md: 12,
            xs: 12
          }}>
          <Header setWorkers={setWorkers} config={config} availableModels={availableModels}/>
          <InventoryDisplay
            isLoading={isLoading}
            workers={workers}
            config={config}
            availableModels={availableModels}
            assignmentsByWorker={assignmentsByWorker}
            onExperimentAssignmentChange={handleExperimentAssignmentChange}
          />
          <Grid size={12}>
            <Box component="p" sx={{textAlign: "center", mt: "30px"}}>Learn more about <a href="https://docs.pioreactor.com/user-guide/create-cluster" target="_blank" rel="noopener noreferrer">inventory and cluster management</a>.</Box>
          </Grid>
        </Grid>
      </Grid>
    </>
  );
}


function ManagePioreactorMenu({unit, isLeader, showSnackbar}){
  const [anchorEl, setAnchorEl] = React.useState(null);
  const open = Boolean(anchorEl);
  const confirm = useConfirm();
  const navigate = useNavigate();
  const [isExporting, setIsExporting] = React.useState(false);
  const [isImporting, setIsImporting] = React.useState(false);
  const [isRepairing, setIsRepairing] = React.useState(false);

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
      const url = window.URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', `${unit}_dot_pioreactor.zip`);
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(url);
    } catch (err) {
      console.error('Export failed:', err);
      if (showSnackbar) {
        showSnackbar('Export failed. Please try again.');
      }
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
      showSnackbar(`Import succeeded. The Pioreactor ${unit} will reboot now.`);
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
    const fileInput = document.getElementById(`import-dot-pioreactor-${unit}`);
    if (fileInput) {
      fileInput.click();
    }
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
    <div>
      <Button
        aria-controls={open ? 'manage-pioreactor-menu' : undefined}
        aria-haspopup="true"
        aria-expanded={open ? 'true' : undefined}
        onClick={handleClick}
      >
        Manage Pioreactor <ArrowDropDownIcon/>
      </Button>
      <Menu
        id="manage-pioreactor-menu"
        anchorEl={anchorEl}
        open={open}
        onClose={handleClose}
        slotProps={{
          list: {
            'aria-labelledby': 'manage-pioreactor-button',
          },
        }}
      >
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
        <MenuItem onClick={handleExport}>
          <ListItemText>Export system archive</ListItemText>
        </MenuItem>
        <MenuItem onClick={handleImportClick}>
          <ListItemText>Import system archive</ListItemText>
        </MenuItem>
        <Divider/>
        <MenuItem onClick={handleRemove} disabled={isLeader} sx={{ color: 'secondary.main' }}>
          <ListItemText>Remove</ListItemText>
        </MenuItem>
      </Menu>
      <Box
        component="input"
        id={`import-dot-pioreactor-${unit}`}
        type="file"
        accept="application/zip"
        sx={{display: 'none'}}
        onChange={handleImport}
      />
      <Backdrop
        sx={{ color: '#fff', zIndex: (theme) => theme.zIndex.modal + 1 }}
        open={isExporting || isImporting || isRepairing}
      >
        <CircularProgress color="inherit" />
      </Backdrop>
    </div>
  );
}

export { AddNewPioreactor, Blink, WorkerCard };
export default Inventory;
