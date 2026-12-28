import { useState, useCallback } from 'react';
import { GymEquipment, PhotoEvidence } from '../types/gymReport';
import { sha256 } from 'js-sha256';

interface PhotoUploaderProps {
  equipmentIndex: number;
  onUpdate: (updated: Partial<GymEquipment>) => void;
  currentEquipment?: GymEquipment;
}

const MAX_PHOTO_SIZE_BYTES = 10 * 1024 * 1024;
const ALLOWED_IMAGE_MIME_TYPES = new Set([
  'image/jpeg',
  'image/jpg',
  'image/png',
  'image/webp'
]);

const PhotoUploader: React.FC<PhotoUploaderProps> = ({
  equipmentIndex: _equipmentIndex,
  onUpdate,
  currentEquipment
}) => {
  const [previewUrls, setPreviewUrls] = useState<string[]>(
    currentEquipment?.photoEvidence.map((p: PhotoEvidence) => p.url) || []
  );
  const [uploadError, setUploadError] = useState<string | null>(null);

  const handleFileChange = useCallback(async (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files || []);
    if (!files.length) return;

    setUploadError(null);
    // Process files: validate magic bytes/size, compress client-side, and hash final compressed payload
    const newPhotoEvidence: PhotoEvidence[] = [];

    for (const file of files) {
      try {
        const lowerName = file.name.toLowerCase();
        const lowerType = (file.type || '').toLowerCase();
        if (lowerType === 'image/svg+xml' || lowerName.endsWith('.svg')) {
          throw new Error(`Formato SVG não permitido: ${file.name}`);
        }
        if (file.size <= 0 || file.size > MAX_PHOTO_SIZE_BYTES) {
          throw new Error(`Arquivo excede o limite de 10MB: ${file.name}`);
        }
        if (lowerType && !ALLOWED_IMAGE_MIME_TYPES.has(lowerType)) {
          throw new Error(`Tipo MIME não suportado (${file.type}): ${file.name}`);
        }
        if (!(await hasValidImageMagicBytes(file))) {
          throw new Error(`Assinatura binária inválida (apenas JPEG, PNG ou WebP): ${file.name}`);
        }

        // 1. Read as data URL for processing
        const dataUrl = await readFileAsDataUrl(file);
        
        // 2. Compress image client-side
        const compressedDataUrl = await compressImage(dataUrl, 1920, 0.85);
        
        // 3. Generate SHA-256 hash on the final compressed output
        const hash = sha256(compressedDataUrl);
        
        // 4. Create PhotoEvidence object
        newPhotoEvidence.push({
          id: `photo-${Date.now()}-${Math.random().toString(36).substr(2, 9)}`,
          url: compressedDataUrl,
          hash,
          description: `Foto capturada em ${new Date().toLocaleString('pt-BR')}`,
          severity: 'INFO',
          timestamp: new Date().toISOString(),
          equipmentTag: currentEquipment?.tag || '',
          category: 'OUTROS'
        });
      } catch (error) {
        const message = error instanceof Error ? error.message : `Erro ao processar ${file.name}`;
        setUploadError(message);
        console.error('Error processing file:', file.name, error);
      }
    }

    if (newPhotoEvidence.length === 0) return;

    // Update equipment with new photos
    const updatedPhotos = [
      ...(currentEquipment?.photoEvidence || []),
      ...newPhotoEvidence
    ];
    
    onUpdate({ photoEvidence: updatedPhotos });
    setPreviewUrls(updatedPhotos.map(p => p.url));
  }, [currentEquipment, onUpdate]);

  const handleRemovePhoto = (index: number) => {
    if (!currentEquipment) return;
    const newPhotos = [...currentEquipment.photoEvidence];
    newPhotos.splice(index, 1);
    onUpdate({ photoEvidence: newPhotos });
    setPreviewUrls(newPhotos.map(p => p.url));
  };

  return (
    <div className="photo-uploader">
      <div className="field">
        <label>Adicionar Fotos de Evidência:</label>
        <input
          type="file"
          accept="image/jpeg,image/png,image/webp"
          multiple
          onChange={handleFileChange}
        />
        <small>Formatos: JPG, PNG, WebP (máx. 10MB cada). Compressão automática em 1920px de largura.</small>
        {uploadError && <small role="alert" className="upload-error">{uploadError}</small>}
      </div>

      {previewUrls.length > 0 && (
        <div className="photos-grid">
          {previewUrls.map((url, index) => (
            <div key={index} className="photo-item">
              <img src={url} alt={`Foto ${index + 1}`} />
              <button 
                onClick={() => handleRemovePhoto(index)}
                className="remove-photo"
              >
                Remover
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

/**
 * Validates binary magic bytes for JPEG, PNG, or WebP files
 */
async function hasValidImageMagicBytes(file: File): Promise<boolean> {
  const header = new Uint8Array(await file.slice(0, 12).arrayBuffer());
  if (header.length < 3) return false;
  if (header[0] === 0xff && header[1] === 0xd8 && header[2] === 0xff) {
    return true;
  }
  if (
    header.length >= 8 &&
    header[0] === 0x89 &&
    header[1] === 0x50 &&
    header[2] === 0x4e &&
    header[3] === 0x47 &&
    header[4] === 0x0d &&
    header[5] === 0x0a &&
    header[6] === 0x1a &&
    header[7] === 0x0a
  ) {
    return true;
  }
  return (
    header.length >= 12 &&
    header[0] === 0x52 &&
    header[1] === 0x49 &&
    header[2] === 0x46 &&
    header[3] === 0x46 &&
    header[8] === 0x57 &&
    header[9] === 0x45 &&
    header[10] === 0x42 &&
    header[11] === 0x50
  );
}

/**
 * Reads a File as Data URL
 */
function readFileAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as string);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

/**
 * Compresses an image client-side using Canvas
 */
async function compressImage(
  dataUrl: string, 
  maxWidth: number,
  quality: number
): Promise<string> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => {
      // Calculate new dimensions maintaining aspect ratio
      const aspectRatio = img.height / img.width;
      const newWidth = Math.min(img.width, maxWidth);
      const newHeight = newWidth * aspectRatio;
      
      // Create canvas and compress
      const canvas = document.createElement('canvas');
      canvas.width = newWidth;
      canvas.height = newHeight;
      
      const ctx = canvas.getContext('2d');
      if (!ctx) {
        reject(new Error('Could not get canvas context'));
        return;
      }
      
      // Draw image to canvas (this compresses it)
      ctx.drawImage(img, 0, 0, newWidth, newHeight);
      
      // Convert to data URL with compression
      // Image format auto-detected from original
      const format = dataUrl.startsWith('data:image/png') ? 'image/png' : 'image/jpeg';
      resolve(canvas.toDataURL(format, quality));
    };
    img.onerror = reject;
    img.src = dataUrl;
  });
}

export default PhotoUploader;