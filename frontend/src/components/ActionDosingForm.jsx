import {useState} from 'react'
import TextField from "@mui/material/TextField";
import Button from "@mui/material/Button";
import Snackbar from './Snackbar';
import Radio from '@mui/material/Radio';
import RadioGroup from '@mui/material/RadioGroup';
import FormControlLabel from '@mui/material/FormControlLabel';
import FormControl from '@mui/material/FormControl';
import InputAdornment from '@mui/material/InputAdornment';
import Alert from "@mui/material/Alert";
import {runPioreactorJob} from "../utils/jobs"
import { experimentPathSegment } from "../utils/url";
import { Box } from "@mui/material";


const actionTextField = {
    padding: "0px 10px 0px 0px",
    width: "140px",
}

const actionToAct = {
  "remove_waste": "Removing waste",
  "add_media": "Adding media",
  "add_alt_media": "Adding alt. media",

}

export default function ActionPumpForm(props) {
  const { action, currentVolumeMl, experiment, job, thresholdMl, unit } = props;
  const EMPTYSTATE = "";
  const [mL, setML] = useState(EMPTYSTATE);
  const [duration, setDuration] = useState(EMPTYSTATE);
  const [openSnackbar, setOpenSnackbar] = useState(false);
  const [snackbarMsg, setSnackbarMsg] = useState("");
  const [textfieldError, setTextfieldError] = useState(false);
  const [dosingMethod, setDosingMethod] = useState("volume")

  const [formErrorDuration, setFormErrorDuration] = useState(false)
  const [formErrorML, setFormErrorML] = useState(false)

  const parsedML = mL === EMPTYSTATE ? null : Number.parseFloat(mL);
  const fieldId = props.pump?.id ?? action
  const named = action.startsWith("pump:")
  const isAddAction = named ? props.pump.tracking === "inflow" : action.startsWith("add")
  const description = props.pump ? "Running " + props.pump.name : actionToAct[action]
  const isVolumeMode = dosingMethod === "volume";
  const isDurationMode = dosingMethod === "duration";
  const hasVolumeInput = mL !== EMPTYSTATE;
  const hasDurationInput = duration !== EMPTYSTATE;
  const hasSafetyThreshold = isAddAction && currentVolumeMl != null && thresholdMl != null;
  const hardRemainingMl = hasSafetyThreshold ? thresholdMl - currentVolumeMl : null;
  const exceedsSafetyThreshold = hasSafetyThreshold && isVolumeMode && parsedML != null && parsedML >= hardRemainingMl;
  const continuousWouldOverflow = dosingMethod === "continuously" && hardRemainingMl != null && hardRemainingMl <= 0;

  function onSubmit(e) {
    e.preventDefault();
    if (exceedsSafetyThreshold || continuousWouldOverflow) {
      setTextfieldError(true)
      return
    }
    if (dosingMethod === "continuously" || (isVolumeMode && hasVolumeInput) || (isDurationMode && hasDurationInput)) {

      var params = {}
      var msg = ""
      if (isVolumeMode){
        params = { ml: parseFloat(mL), source_of_event: "UI"};
        msg = `${description} until ${mL}mL is ${isAddAction ? "added" : "removed"}.`
      } else if (isDurationMode) {
        params = { duration: parseFloat(duration), source_of_event: "UI"}
        msg = `${description} for ${duration} seconds.`
      } else {
        params = {continuously: null, source_of_event: "UI"}
        msg = isAddAction ? `${description} to the maximum safe volume.` : `${description} continuously`
      }

      runPioreactorJob(unit, experiment, named ? "pump" : action, named ? [props.pump.name] : [], params)
      setSnackbarMsg(msg)
      setOpenSnackbar(true);
    }
    else {
      setTextfieldError(true)
    }

  }

  function stopPump() {
    fetch(`/api/workers/${unit}/jobs/stop/job_name/${action}/experiments/${experimentPathSegment(experiment)}`, {method: "POST"})
    .catch(() => {
      setSnackbarMsg("Failed to stop the pump. Try again.")
      setOpenSnackbar(true)
    });
  }

  const handleSnackbarClose = () => {
    setOpenSnackbar(false);
  };

  function handleNumericChange(e, setValue, setError) {
    setTextfieldError(false)
    setValue(e.target.value);
    setError(e.target.value !== EMPTYSTATE && Number.isNaN(Number(e.target.value)))
  }

  function handleRadioChange(e) {
    setDosingMethod(e.target.value);
  }

  return (
    <Box id={fieldId} sx={{padding: "10px 0px 0px 0px"}}>
      <FormControl>
        <RadioGroup
          aria-label="how to dose"
          name={"how-to-dose-" + fieldId}
          value={dosingMethod}
          onChange={handleRadioChange}
        >
          <Box sx={{mb: "10px", maxWidth: "260px", display: "flex", justifyContent: "space-between"}}>
            <FormControlLabel value="volume" control={<Radio />} label="Volume" />
            <TextField
              name="mL"
              autoComplete={"off"}
              error={formErrorML || textfieldError}
              value={mL}
              size="small"
              id={fieldId + "_mL"}
              variant="outlined"
              type="number"
              onChange={(e) => handleNumericChange(e, setML, setFormErrorML)}
              disabled={!isVolumeMode}
              sx={actionTextField}
              slotProps={{
                htmlInput: {
                  'aria-label': 'Dose volume in mL',
                  min: 0,
                  step: 1,
                  ...(hardRemainingMl != null ? { max: Math.max(hardRemainingMl, 0) } : {}),
                },
                input: {
                  endAdornment: <InputAdornment position="end">mL</InputAdornment>,
                },
              }}
            />
          </Box>
          <Box sx={{mb: "10px", maxWidth: "260px", display: "flex", justifyContent: "space-between"}}>
            <FormControlLabel value="duration" control={<Radio />} label="Duration" />
            <TextField
              name="duration"
              autoComplete={"off"}
              value={duration}
              error={formErrorDuration || textfieldError}
              size="small"
              id={fieldId + "_duration"}
              variant="outlined"
              type="number"
              disabled={!isDurationMode}
              onChange={(e) => handleNumericChange(e, setDuration, setFormErrorDuration)}
              sx={actionTextField}
              slotProps={{
                htmlInput: {
                  'aria-label': 'Pump duration in seconds',
                },
                input: {
                  endAdornment: <InputAdornment position="end">s</InputAdornment>,
                },
              }}
              />
          </Box>
          {(!named || isAddAction) && <FormControlLabel value="continuously" control={<Radio />} label={isAddAction ? `Fill to max` : "Run continuously"} />}
        </RadioGroup>
      </FormControl>


      <Box sx={{display: "flex", mt: '5px'}}>
        <Button
          disabled={(formErrorML && isVolumeMode) || (formErrorDuration && isDurationMode) || exceedsSafetyThreshold || continuousWouldOverflow || (job?.state === "ready")}
          type="submit"
          variant="contained"
          size="small"
          color="primary"
          onClick={onSubmit}
          sx={{mr: '10px'}}
        >
          Start
        </Button>
        <Button
          size="small"
          color="secondary"
          variant="contained"
          disabled={ !named && (job?.state !== "ready") && (unit !== "$broadcast")} // always allow for "stop" in the "Manage all" dialog
          onClick={stopPump}
        >
          Stop
        </Button>
      </Box>
      {isAddAction && parsedML > 0 && exceedsSafetyThreshold && (
        <Alert severity="warning" sx={{ mt: 1 }}>
          Entered volume exceeds the estimated headroom.
        </Alert>
      )}
      {continuousWouldOverflow && (
        <Alert severity="warning" sx={{ mt: 1 }}>
          Estimated vial volume is already at the maximum safe volume.
        </Alert>
      )}
      <Snackbar
        open={openSnackbar}
        onClose={handleSnackbarClose}
        message={snackbarMsg}
        autoHideDuration={7000}
        key={"snackbar" + unit + action}
      />
    </Box>
  );
}
