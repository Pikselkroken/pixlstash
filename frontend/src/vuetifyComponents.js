// The Vuetify components a template can use without importing them. The browser
// loads each of them, with its styles, before the app shows. A tag missing here
// loses its look and behaviour. `vuetifyComponents.test.js` keeps this list
// equal to the templates.

// VApp gives the page's root element the classes `v-layout` and
// `v-layout--full-height`. Vuetify keeps their styles with VLayout.
import "vuetify/lib/components/VLayout/VLayout.css";

export {
  VAlert,
  VApp,
  VCheckbox,
  VCheckboxBtn,
  VChip,
  VIcon,
  VMenu,
  VOverlay,
  VProgressCircular,
  VSelect,
  VSlider,
  VSnackbar,
  VSwitch,
  VTab,
  VTabs,
  VWindow,
  VWindowItem,
} from "vuetify/components";
