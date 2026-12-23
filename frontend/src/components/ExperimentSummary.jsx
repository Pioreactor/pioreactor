import { experimentPathSegment } from "../utils/url";
import PageHeader from "./PageHeader";
import React from 'react'
import dayjs from "dayjs";
//import dayjs from "dayjs";
import Card from '@mui/material/Card';
import CardContent from '@mui/material/CardContent';
import ButtonBase from '@mui/material/ButtonBase';
import ExpandMoreIcon from '@mui/icons-material/ExpandMore';
import {Chip, Typography} from '@mui/material';
import Box from '@mui/material/Box';
import OutlinedInput from '@mui/material/OutlinedInput';
import Alert from '@mui/material/Alert';
import CalendarTodayIcon from '@mui/icons-material/CalendarToday';
import TimelapseIcon from '@mui/icons-material/Timelapse';
import { Link } from 'react-router';
import ManageExperimentMenu from "./ManageExperimentMenu";


class EditableDescription extends React.Component {
  constructor(props) {
    super(props);
    this.contentEditable = React.createRef();
    this.state = {
      desc: this.props.experimentMetadata.description ?? "",
      recentChange: false,
      savingLoopActive: false,
    };
  }

  componentDidUpdate(prevProps) {
    if (this.props.experimentMetadata !== prevProps.experimentMetadata) {
      this.setState({ desc: this.props.experimentMetadata.description ?? "" });
    }
  }

  saveToDatabaseOrSkip = () => {
    if (this.state.recentChange) {
      this.setState({recentChange: false})
      setTimeout(this.saveToDatabaseOrSkip, 150)
    } else {
      fetch(`/api/experiments/${experimentPathSegment(this.props.experimentMetadata.experiment)}`, {
          method: "PATCH",
          body: JSON.stringify({description: this.state.desc}),
          headers: {
            'Accept': 'application/json',
            'Content-Type': 'application/json'
          }
        }).then(async res => {
          if (res.ok){
            this.props.updateExperiment(await res.json());
          }
        })
        this.setState({savingLoopActive: false})
      }
  }

  onFocus = evt => {
    evt.target.style.height = evt.target.scrollHeight + 'px'
  }

  handleChange = evt => {
    evt.target.style.height = evt.target.scrollHeight + 'px'
    this.setState({desc: evt.target.value});
    this.setState({recentChange: true})
    if (this.state.savingLoopActive){
      return
    }
    else {
      this.setState({savingLoopActive: true})
      setTimeout(this.saveToDatabaseOrSkip, 150)
    }
  };


  render = () => {
    return (
      <Box sx={{padding: "0px 5px 0px 5px"}}>
        <OutlinedInput
          placeholder={"Provide a description of your experiment."}
          id="description-box"
          inputProps={{ 'aria-label': 'Description' }}
          multiline
          fullWidth={true}
          onChange={this.handleChange}
          value={this.state.desc}
          sx={{padding: "10px 5px 10px 5px",  fontSize: "14px", fontFamily: "Roboto", width: "100%", overflow: "hidden"}}
        />
      </Box>
    )
  };
};



function ExperimentSummary({experimentMetadata, updateExperiment, showAssignmentAlert=false}){
  const [descriptionOpen, setDescriptionOpen] = React.useState(
    () => localStorage.getItem('experimentDescriptionOpen') !== 'false'
  );
  const toggleDescription = () => {
    const open = !descriptionOpen;
    setDescriptionOpen(open);
    localStorage.setItem('experimentDescriptionOpen', String(open));
  };
  const experiment = experimentMetadata.experiment
  const startedAt = experimentMetadata.started_at
  const deltaHours = experimentMetadata.delta_hours
  const tags = Array.isArray(experimentMetadata.tags) ? experimentMetadata.tags : []
  return(
    <React.Fragment>
      <Box>
        <PageHeader
          title={experiment}
          actions={(
            <ManageExperimentMenu experiment={experiment}/>
          )}
        />
        <Box sx={{mt: 0, mb: 1.5, display: "flex", flexDirection: "row", justifyContent: "flex-start", flexFlow: "wrap"}}>
          <Typography variant="subtitle2" sx={{flexGrow: 1}}>
            <Box sx={{display:"inline"}}>
              <Box sx={{ fontWeight: "fontWeightBold", display:"inline-block" }}>
                <CalendarTodayIcon sx={{ fontSize: 12, verticalAlign: "-1px" }}/> Experiment started at:&nbsp;
              </Box>
              <Box sx={{ fontWeight: "fontWeightRegular", mr: "1%", display:"inline-block" }}>
                {(startedAt !== "") &&
                <span>{dayjs(startedAt).format("dddd, MMMM D, YYYY, h:mm a")}</span>
                }
              </Box>
            </Box>

            <Box sx={{display:"inline"}}>
              <Box sx={{ fontWeight: "fontWeightBold", display:"inline-block" }}>
                <TimelapseIcon sx={{ fontSize: 12, verticalAlign: "-1px"  }}/> Hours elapsed:&nbsp;
              </Box>
              <Box sx={{ fontWeight: "fontWeightRegular", mr: "1%", display:"inline-block" }}>
               {deltaHours}h
              </Box>
            </Box>

            <Box
              component="span"
              sx={{display: "inline-flex", alignItems: "center", gap: 1, flexWrap: "wrap"}}
            >
              {tags.length > 0 && (
                <React.Fragment>
                  <Typography component="span" variant="subtitle2" sx={{minWidth: "fit-content"}}>
                    <Box sx={{ fontWeight: "fontWeightBold" }}>Tags:</Box>
                  </Typography>
                  {tags.map((tag) => <Chip key={tag} label={tag} size="small" variant="outlined" />)}
                </React.Fragment>
              )}
            </Box>
          </Typography>
        </Box>
      </Box>
      {showAssignmentAlert &&
        <Alert severity="info" sx={{ mb: 1 }}>
          No Pioreactors are currently assigned to this experiment. <Link to="/pioreactors"> Assign Pioreactors</Link>
        </Alert>
      }
      <Card >
        <ButtonBase
          disableRipple
          onClick={toggleDescription}
          aria-expanded={descriptionOpen}
          aria-controls="experiment-description-content"
          sx={{ width: '100%', minHeight: 44, px: 2, justifyContent: 'space-between' }}
        >
          <Typography  sx={{ fontWeight: 700 }} component="span" variant="body2" color="text.secondary" >Description</Typography>
          <ExpandMoreIcon sx={{ transform: descriptionOpen ? 'rotate(180deg)' : 'none', color: 'text.secondary' }} />
        </ButtonBase>
        <CardContent id="experiment-description-content" hidden={!descriptionOpen} sx={{p: 1, pt: 0, '&:last-child': { pb: 1 }}}>
          <EditableDescription experimentMetadata={experimentMetadata} updateExperiment={updateExperiment} />
        </CardContent>
      </Card>
    </React.Fragment>
  )
}


export default ExperimentSummary;
