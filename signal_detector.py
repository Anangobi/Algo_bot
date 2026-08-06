import cv2
import numpy as np
from datetime import datetime
import os
from logger import setup_logger

logger = setup_logger(__name__)

class SignalDetector:
    """
    Detects trading signals (BUY, SELL, EXIT) from chart screenshots
    """
    
    def __init__(self, detection_method="CUSTOM"):
        """
        Initialize Signal Detector
        
        Args:
            detection_method: Method to use for detection (CUSTOM, COLOR_DETECTION, etc.)
        """
        self.detection_method = detection_method
        self.last_detected_signal = None
        self.signal_history = []
        
        # Color ranges for signal detection (customize based on your strategy)
        # Format: (color_name, lower_bgr, upper_bgr)
        self.color_ranges = {
            'BUY': {
                'lower': np.array([100, 200, 0]),    # Blue-Green
                'upper': np.array([150, 255, 100])
            },
            'SELL': {
                'lower': np.array([0, 0, 150]),      # Red
                'upper': np.array([100, 100, 255])
            },
            'EXIT': {
                'lower': np.array([0, 150, 150]),    # Yellow
                'upper': np.array([100, 255, 255])
            }
        }
    
    def detect_signal(self, image_path):
        """
        Detect signal from chart screenshot
        
        Args:
            image_path: Path to the screenshot
            
        Returns:
            Dictionary with signal details or None
        """
        if not os.path.exists(image_path):
            logger.warning(f"Image not found: {image_path}")
            return None
        
        try:
            # Read the image
            image = cv2.imread(image_path)
            
            if image is None:
                logger.warning(f"Could not load image: {image_path}")
                return None
            
            # Detect signals based on method
            if self.detection_method in ["CUSTOM", "IMAGE_RECOGNITION"]:
                signal = self._detect_custom_signals(image)
            elif self.detection_method == "COLOR_DETECTION":
                signal = self._detect_color_signals(image)
            else:
                logger.warning(f"Unknown detection method: {self.detection_method}")
                return None
            
            if signal:
                # Add to history
                signal['timestamp'] = datetime.now()
                signal['image_path'] = image_path
                self.signal_history.append(signal)
                # NOTE: last_detected_signal is deliberately NOT set here.
                # is_new_signal() compares against it, so setting it now would
                # make every signal compare equal to itself and be discarded as
                # a duplicate - the bot would never trade. is_new_signal() owns
                # this field and updates it only when it accepts a new signal.
                logger.info(f"Signal detected: {signal['signal_type']} at {signal['timestamp']}")
            
            return signal
            
        except Exception as e:
            logger.error(f"Error detecting signal: {str(e)}")
            return None
    
    def _detect_custom_signals(self, image):
        """
        Custom signal detection logic - modify this based on your strategy
        
        Args:
            image: OpenCV image
            
        Returns:
            Dictionary with signal details or None
        """
        # This is a placeholder - implement your custom signal detection logic here
        # You can look for:
        # - Specific colors or patterns
        # - Text overlays (using OCR)
        # - Arrow indicators
        # - Moving average crossovers
        # - Price action patterns
        
        logger.debug("Running custom signal detection")
        
        # Example: Check for color-based signals
        signal = self._detect_color_signals(image)
        
        return signal
    
    def _detect_color_signals(self, image):
        """
        Detect signals based on color detection
        
        Args:
            image: OpenCV image
            
        Returns:
            Dictionary with signal details or None
        """
        try:
            # Convert BGR to HSV for better color detection
            hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
            
            detected_signals = []
            
            for signal_type, color_range in self.color_ranges.items():
                # Create mask for this color
                mask = cv2.inRange(hsv, color_range['lower'], color_range['upper'])
                
                # Find contours
                contours, _ = cv2.findContours(mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
                
                if contours and len(contours) > 0:
                    # Get the largest contour
                    largest_contour = max(contours, key=cv2.contourArea)
                    area = cv2.contourArea(largest_contour)
                    
                    # If area is significant, consider it a signal
                    if area > 100:  # Threshold - adjust based on your needs
                        x, y, w, h = cv2.boundingRect(largest_contour)
                        detected_signals.append({
                            'signal_type': signal_type,
                            'position': {'x': x, 'y': y, 'width': w, 'height': h},
                            'area': area,
                            'confidence': min(area / 10000, 1.0)  # Confidence 0-1
                        })
            
            # Return the highest confidence signal
            if detected_signals:
                return max(detected_signals, key=lambda x: x['confidence'])
            
            return None
            
        except Exception as e:
            logger.error(f"Error in color detection: {str(e)}")
            return None
    
    def get_signal_history(self, limit=None):
        """
        Get signal history
        
        Args:
            limit: Maximum number of records to return
            
        Returns:
            List of signals
        """
        if limit:
            return self.signal_history[-limit:]
        return self.signal_history
    
    def is_new_signal(self, current_signal):
        """
        Check if the current signal is different from the last one
        
        Args:
            current_signal: Current signal dictionary
            
        Returns:
            True if signal is new
        """
        if not self.last_detected_signal:
            self.last_detected_signal = current_signal
            return True

        is_new = (
            current_signal['signal_type'] != self.last_detected_signal['signal_type']
            or current_signal.get('position') != self.last_detected_signal.get('position')
        )

        # Only advance the marker when we accept the signal, so a repeated
        # signal keeps comparing against the last ACCEPTED one.
        if is_new:
            self.last_detected_signal = current_signal

        return is_new
    
    def set_custom_colors(self, signal_type, lower_bgr, upper_bgr):
        """
        Set custom color range for a signal type
        
        Args:
            signal_type: BUY, SELL, or EXIT
            lower_bgr: Lower color boundary in BGR
            upper_bgr: Upper color boundary in BGR
        """
        if signal_type not in self.color_ranges:
            self.color_ranges[signal_type] = {}
        
        self.color_ranges[signal_type]['lower'] = lower_bgr
        self.color_ranges[signal_type]['upper'] = upper_bgr
        logger.info(f"Custom color set for {signal_type}")
